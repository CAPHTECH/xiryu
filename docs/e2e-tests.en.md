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
inside any checkout, and runs only the unpacked files.

| Phase | Environment | What must hold |
| :--- | :--- | :--- |
| A | no checkout, no Python on `PATH`, no `XIRYU_*`, no `cadical` on `PATH` | The README 60-second demo (`<!-- readme-demo -->`) prints the README's stdout (after elapsed times such as `in 0.10s` are normalized) and exit codes, and `domain extract -o` must write its file: the committed output is deleted from the demo copy first. This covers the built-in declarative templates `cluster` / `config_policy` and `domain extract terraform`. Every **native** row of the README `cli-coverage` table runs with a pinned exit code and output (`forge` / `domain new --declarative` use `cat` / `cmd /c type` as the LLM, run from a work directory whose path contains a space). The **delegated** rows fail closed with exit 2, empty stdout and a message that names the missing Python, with two exceptions: `domain list` (checkout has Python DSFLs) falls back to the native listing and exits 0, as the table says, and `domain new` (Python DSFL) is not run (see below). |
| B | `--home`: a stub `xiryu-forge/delegate.py` that records its argv, plus Python | The probes of `tests/test_cli_coverage.py`, run against the archive binary. Every row is native or delegated as the table says. A delegated run's argv, stdout, stderr and exit code pass through unchanged. |
| C | the archive plus Python, no `XIRYU_HOME` (`--home` supplies only input files) | The delegated rows run for real from the archive's `share/xiryu` on its kernels and solver. Exit codes 0 / 1 / 3 / 5 pass through. Runs with deterministic output print the same stdout as `python3 xiryu-forge/delegate.py` (after elapsed times are normalized) with the same exit code. |

Rows without an explicit entry (`native_cases()`, `FAIL_CLOSED`, `REAL_DELEGATED`; an entry is a case or
the reason it is not run), for example rows that later changes add, get a generic check derived from the
row's command words, and the run lists them in `note:` lines:

- native, phase A: `xiryu <words> --help` exits 0 natively and prints `usage: xiryu <words> ...`;
- delegated, phase A: the bare `xiryu <words>` exits 2 with empty stdout and the "runs through xiryu-forge/delegate.py,
  which needs Python 3.11+" message;
- delegated, phase C: `xiryu <words> --help` is delegated and prints exactly what
  `python3 xiryu-forge/delegate.py <words> --help` prints, both with exit 0 and a `usage:` line.

A row naming a command that neither binary nor `xiryu-forge/delegate.py` has fails these checks; it does not pass
vacuously. An explicit case is still the stronger check, so add one when you add a row. `--phases` takes a non-empty subset of `ABC`; anything else is a usage error
(exit 2).

`domain new` (Python DSFL) does not run in phases A and C. It needs two different LLM answers, which a
canned non-Python LLM cannot give, and in phase C it would also write into the unpacked `share/xiryu`. Phase B checks
its delegation.

Since Issue #53, phase A runs `refine` and `structure` on `.xry` files without
Python. Both commands left `xiryu-forge/delegate.py` in Issue #137 (P2b, P2c), so phase C no longer
compares them with the Python CLI. Phase A also checks that `structure --domain
approval_flow` (a Python DSFL) exits 2 without Python because `structure` supports declarative DSFLs only.

The archive has carried the Python sources since the release after v0.8.1; before that, phase C ran them from a
clean copy of the checkout. It originally found a bug in delegation. When a delegated command ran from an unpacked archive with
`XIRYU_HOME` set to a plain checkout, the Python fallback could not find `xiryu-kernel` / `xiryu-tt`, and
`check --json-out`, `refine` and `structure` exited 2 with `kernel binary not built`. The native binary now
passes the kernels next to it to the fallback as `XIRYU_KERNEL` / `XIRYU_TT`, as it already did with
`cadical`. It does this only when the variable is unset, the binary is not a checkout build, and the
checkout in `XIRYU_HOME` has no build of that kernel of its own (an executable
`xiryu-kernel/target/release/<bin>` or `target/debug/<bin>`, where `runner._resolve_default_kernel`
looks). A checkout with a build keeps using its own kernels, since the variables would take precedence.
Since Issue #137 the Rust forge is mandatory in `xiryu-forge/delegate.py`, so the native binary passes the `xiryu-forge`
next to it as `XIRYU_FORGE` under the same rule (checkout build looked for in `xiryu-forge-rs/target/`).

**Where it runs.** In `release.yml`, the smoke step runs it after `package_release.py smoke` on
`linux-x86_64`, `linux-aarch64`, `darwin-aarch64` and `windows-x86_64`. The `--fast` suite runs it through
`tests/test_archive_e2e.py` against an archive packed from the local build. That run uses `--quick`, which
leaves out the three phase C runs that start a Python DSFL gate. With a cold gate cache, one such run takes
from about 10 s to over a minute, depending on the gate and the host: `check --domain sql_migration` took 11 s
on a 32-core Linux machine (one run, #76) and 21-35 s with 3 cores (#72); the 60/30 `approval_flow` gate took 63 s
with 3 cores (#72). All four release targets run the full phase C, including the
`domain check --count 60 --fresh-count 30 approval_flow` gate and its fault injection.

**Historical Intel Mac runs.** Before macOS releases moved to Apple Silicon only, CI tested the
Intel archive under Rosetta 2 on an arm64 runner. The full `approval_flow` gate, which started
about 27,000 kernel and solver processes in a Linux measurement, exceeded the 600 s limit in three
December 2026 release runs. The preceding run took 1015 s for phase C. The native platforms
took 60–360 s. The reduced run substituted two generated `approval_flow` cases (2026:0 and 2026:1)
for the full gate and retained the live `sql_migration` gate.

In release run 48907040655, reduced phase C took 298 s under Rosetta 2. The `sql_migration`
`check` and `domain verify` runs took 118.4 s and 115.9 s respectively. On Linux, a cached
second run took 0.66 s after an 11 s first run on 32 cores. The Rosetta run did not log stderr
for successful commands, so the reason for the apparent lack of cache reuse is unknown.

## 2. macOS full suite (`ci.yml` `full-suite-macos`)

Start **Actions → CI → Run workflow** (`workflow_dispatch`) for manual QA. The
`full-suite-macos` matrix schedules three jobs on separate `macos-latest` runners
(Apple Silicon). Each builds the release binaries. To match the macOS archive,
each also builds the pinned arm64 CaDiCaL with `sh packaging/build_cadical.sh darwin "$RUNNER_TEMP/xiryu-tools/cadical"`.
A failed job leaves the other two running. Each has a 240-minute limit.

| `matrix.part` | Selection | Additional checks |
|---|---|---|
| `dsl` | `-p test_domain_dsl.py` | Full `domain check approval_flow` and `domain check sql_migration` |
| `fast` | `--fast` | `python3 -m unittest discover -s tests/differential -v` |
| `tv` | `-p test_domain_tv.py` | Kernel tests and `cargo test --workspace` for Forge |

Each selection uses `python3 tests/run_tests.py -v --top-slow 25` with the argument shown (the Rust
forge is mandatory since Issue #137; there is no pure-Python run any more). Its step summary records
elapsed time, up to 25 slowest tests and any failures, errors or skips. All three selections require
`skipped=0`.

The three selections together cover the full discovery list exactly once.
[`tests/run_tests.py`](../tests/run_tests.py) excludes only `HEAVY_MODULES`
(`test_domain_dsl` and `test_domain_tv`) from `--fast`, so the `fast` selection covers all fast tests (#56).
At `8b55f7f`, local discovery found 925 fast tests among 1,022 total. These counts are historical.

In [QA run 49065934281](https://github.com/CAPHTECH/xiryu/actions/runs/49065934281), `fast` took
41 min 12 s, `dsl` 33 min 59 s and `tv` 39 min 37 s. The three macOS jobs used 114 min 48 s
of combined runner time and overlapped within the 41 min 14 s elapsed across all 12 successful jobs.
The single macOS job on the [first attempt of `main` run 49058477025](https://github.com/CAPHTECH/xiryu/actions/runs/49058477025)
passed in 111 min 16 s. Each layout was measured once, and Linux `full-suite` was interrupted
on that first attempt.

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

The loop runs through both `python3 xiryu-forge/delegate.py` and the native binary (which hands `--json` and `trace` to
`xiryu-forge/delegate.py`).

## Fault injection

| Test | Fault | Caught as |
| :--- | :--- | :--- |
| `test_archive_e2e` | archive without `xiryu-tt` | `archive: ... missing: ['xiryu-tt']` |
| `test_archive_e2e` | `xiryu-tt` replaced by a script that passes the protocol handshake and refuses every proof | only the native `prove` row fails (exit 1, want 0) |
| `test_archive_e2e` | README: a native row `domain gc` (no such command) / `domain init` flipped to delegated / a wrong demo exit code | `phase A native ... (generic)` (`domain gc --help` exits 2) / `phase A fail-closed ... (generic)` (`domain init` is not delegated) / `phase A demo: ...` |
| `test_archive_e2e` | native binary without the kernel hand-off | `DelegationHandsArchiveKernelsTest` fails; phase A now checks core and declarative JSON reports directly in the archive (#137 P5) |
| `test_archive_e2e` | hand-off that ignores the checkout's own kernel build | `DelegationHandsArchiveKernelsTest` fails (the archive's `xiryu-tt` ran although the checkout has a debug build) |
| `test_archive_e2e` | README rows a later change might add: `frobnicate` (no such command) / `trace frob` (delegated, but not a `xiryu-forge/delegate.py` command) / `trace refine` (again) (real) | `frobnicate` fails the generic checks of phases A and C; `trace frob` fails phase C; the real row passes and is listed in the notes. With the phase C comparison disabled, or the phase A message requirement dropped, this test fails |
| Historical Intel Mac archive test | reduced phase C omitted the two replacement `approval_flow` cases | `test_emulated_runs_the_stand_ins_and_says_so` failed |
| `test_archive_e2e` | `domain extract -o` that prints success and exits 0 but writes nothing | a `phase A demo:` problem saying `domain extract` did not write the file, and the next demo step fails |
| `test_agent_loop_e2e` | `check --json` result without `violated` | `LoopError: VIOLATION without a 'violated' property` |
| `test_agent_loop_e2e` | counterexample trace missing its last step | `LoopError: counterexample not reproduced` (`trace check` says `CONFORMS`) |
| `test_agent_loop_e2e` | fix applied to the spec only | `LoopError: the fixed implementation still takes the counterexample run` |
