# Rust port status: Issue #1 roadmap vs. code and benchmarks

> **Historical.** This audit describes the code at the commits named below. Since then (Issue #137) the Rust
> frontend is canonical: P1b made the forge mandatory and removed both modes, so `XIRYU_NO_RUST_FORGE` and
> `XIRYU_REQUIRE_RUST_FORGE` (used throughout this file) no longer exist, nor do the Python/Rust parity tests;
> P2b deleted the Python implementations of `meta`, `forge`, `prove` (the `tt_bridge` synthesis), `refine`, the
> declarative gate and `domain new` (`mutator.py`, `declarative_meta.py`, `forge.py`, `tt_bridge.py`, `refine.py`,
> `declarative_gate.py`, `domain_forge.py`), and P2c deleted `structure_audit.py`, so `python3 xiryu.py meta` /
> `refine` / `structure` / ... below no longer run. The
> current contract is the README section "Native `xiryu` vs `python3 xiryu.py`" and [ci.en.md](ci.en.md).

Audit of [Issue #1](https://github.com/CAPHTECH/xiryu/issues/1) (staged Rust port of the Python
`xiryu-forge` layer) against this branch (`main` @ `75c2a75` merged into the open PR stack
#30 → #31 → #32 → #38) and against benchmarks run on one Linux machine.

Status values:

- **done**: the item exists in code and a test covers it (both are named).
- **partial**: some of the item exists; the missing part is named.
- **not done / not met**: measured or checked, and it does not hold. **met** is used for a
  quantitative acceptance criterion that the measurement satisfies.
- **superseded**: a later decision replaced the item; the decision is cited.

Marks: **[R]** = a judgement or a noisy number (the reason is given), **[U]** = not checked.

## Issue #52 update

On the 16-flag workload the Rust worker verified 2,746,684 states in a median
of 1.51 s after the bitmap and fixed-assignment changes [R]. The 64-bit layout covers this workload. Wider states and
domains with more than 64 values still use the vector implementation. A
completed Python search confirmed the same verdict, depth and state count.
The Rust worker met the fivefold memory reduction target on the 16-flag input
[R]. See the Phase 2 measurements below for smaller cases and RSS accounting.

## Original audit summary (before Issue #52)

The Phase 5 table below records the later decision on follow-up C (#54).

- Every phase has merged code (PRs #5, #6, #10, #12, #16–#21) and parity tests that pass in both
  modes. The functional parts that are missing: bit-packed states (Phase 2), the `structure` /
  `refine` orchestration and native commands (Phase 3 / 6), the `domain_engine.py` gate runner in
  Rust (Phase 5, partly superseded by #27 / PR #38), and, at the time of the audit, a macOS test job.
- Quantitative acceptance criteria measured on one Linux host: CNF generation 11.6–14.9× (met);
  1-step TV end to end 2.3–2.9× at the audit (not met, including the solver per #81; 4.1× for SQL and
  5.4× for approval flow on 2026-12-13, 4.4× and 6.2× on 2026-12-14 after the AST DAG request encoding,
  see Phase 1); the Issue's
  16-flag explicit search hit the 60 s limit in Rust (not met at the time of the audit, Rust finished it in 354 s).
  Explorer memory is about the same as Python, not 1/5 (not met); `test_refine` was 1.17× **slower**
  in the Rust mode, not 1/5 (not met; 0.85–0.94 on 2026-12-13). #53 replaced this criterion with the
  native / Python CLI `refine` ratio, 0.026 on 2026-12-13; the `test_refine` ratio is now a reference
  value (see Phase 3). Whole test modules and the `sql_migration` gate are 12–57 %
  slower in the Rust mode on this host.
- Python-free: the native binary ran all 9 declarative gates, `check --domain` and `prove` with no
  Python reachable. At audit time, `refine`, `structure`, `trace`, `check --json` and Python DSFLs needed
  `xiryu.py`.
- So Issue #1 is not complete. The gaps are grouped as follow-ups (referenced in the tables below):
  **A** bit-packed explicit search that finishes the 16-flag case; **B** native `refine` /
  `structure`; **C** decide the Rust port of the Python-DSFL gate runner vs. the #27 decision;
  **D** a kernel line-count budget in CI (done in #55); **E** a macOS test job (now in manual QA).

## Benchmarks

### Setup and how to read the numbers

- Host: Linux x86_64, 32 cores, 78 GiB RAM, Python 3.13.5, CaDiCaL 1.7.3, release builds of
  `xiryu-kernel` and `xiryu-forge-rs`.
- **Other agents were using the machine at the same time.** The load average was 11–22 during the
  CNF / TV / explore runs, 31–105 during a first test-module / gate run, and 4–17 during the rerun
  that the table reports. Ratios are
  more trustworthy than absolute seconds. Every number in this audit is the median of 3 runs; min and max are in the
  JSON (`--json`). The TV, explore, test-module and gate measurements ran every Python run before every
  Rust run. The CNF measurement has alternated the two modes since it was added (d71c438). Since
  2026-12-13 the other measurements alternate as well, one run at a time, so a load change affects
  both sides. A row is marked [R] when max/min > 1.2 or the result is near a threshold.
- "Python" = `XIRYU_NO_RUST_FORGE=1`, "Rust" = `XIRYU_REQUIRE_RUST_FORGE=1`, both on this host. The
  Issue's own figures (61.9 s, 52.7 s, ...) were taken on a 4-vCPU GitHub runner before the port, so
  they are not the "before" side of any ratio here.
- macOS and Windows were not measured [U].

Commands (from the repository root; cadical on PATH or `XIRYU_CADICAL` set):

```sh
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release && cargo build --release --example cnf_throughput)
python3 benchmarks/bench_issue1_acceptance.py --only cnf,tv,explore --repeat 3 --json a.json
python3 benchmarks/bench_issue1_acceptance.py --only explore --explore aflow_11f_2c --repeat 3
XIRYU_REQUIRE_RUST_FORGE=1 python3 benchmarks/bench_issue1_acceptance.py --worker explore aflow_16f_2c 600
python3 benchmarks/bench_issue1_acceptance.py --only tests,gate --repeat 3 --json c.json
python3 benchmarks/bench_issue1_acceptance.py --only tv,refine-cli --repeat 6 --json d.json
```

### Results

Phase 1: CNF generation only (no solver), seconds per iteration of "parse + every phase CNF + DIMACS
bytes"; load average 11–22.

| Workload | Phases / clauses | Python | Rust | Speedup | Same DIMACS bytes |
| :--- | :--- | ---: | ---: | ---: | :--- |
| `examples/db/expand_contract_safe.sqlm` → `.xry` (bmc, steps 13) | 15 / 145,681 | 0.292 s | 0.0253 s | 11.6× | yes (2.1 MB) |
| 16-flag `approval_flow` (`_large_spec()`) → `.xry` (bmc, steps 12) | 14 / 1,507,402 | 2.364 s | 0.172 s | 13.8× | yes (21.3 MB) |
| `examples/poc_ltl/liveness_approval.xry` (ltl) | 3 / 251 | 0.53 ms | 0.036 ms | 14.9× [R] (sub-ms) | yes |

Phase 1: 1-step DRAT translation validation, end to end (every obligation is solved by cadical and,
when UNSAT, checked by `xiryu-kernel`, in both modes); load average 11–22.

| Workload | Obligations | Python | Rust | Speedup |
| :--- | ---: | ---: | ---: | ---: |
| `expand_contract_safe.sqlm` | 21 | 0.114 s | 0.049 s | 2.3× |
| 16-flag `approval_flow` (149 transitions) | 152 | 0.791 s | 0.272 s | 2.9× |

Phase 2: explicit search `domain_tv.explore` with a 60 s deadline. "Python peak RSS (growth)" is the
worker process; "Rust worker peak RSS" is the whole `xiryu-forge serve` child (an idle worker is
about 5–7 MiB). Load average 11–55.

| Workload (all: 2 counters 0..10, horizon 12) | Python | Rust | Speedup | Python peak RSS (growth) | Rust worker peak RSS |
| :--- | :--- | :--- | ---: | ---: | ---: |
| 11 flags, 13 transitions | 29.6 s, VERIFIED, 68,068 states [R] (27.9–34.5 s) | 2.93 s, VERIFIED, 68,068 states [R] (2.7–4.1 s) | 10.1× | 51 MiB (+22) | 29 MiB |
| 13 flags, 15 transitions (`_ENV15`) | 60 s budget hit (3/3) | 8.5 s, VERIFIED, 212,960 states | ≥ 7.0× | 101–105 MiB at the deadline | 59 MiB |
| **16 flags, 149 transitions (`_large_spec()`, the Issue's case)** | 60 s budget hit (3/3) | **60 s budget hit (3/3)** | — | 111 MiB at the deadline | 208 MiB at the deadline |
| same, Rust only, 600 s deadline, 1 run | — | 354 s, VERIFIED, 2,746,684 states [R] (1 run, load 31–55) | — | — | 860 MiB |

Phase 2 after the first Issue #52 changes (bit-packed states and compiled transition tables).
The two revisions ran at different loads on a shared Linux host
[R]. Each timed run used a 60 s deadline unless specified.

| Measurement (16 flags, 149 transitions) | Before (`main` @ `4669772`) | After (Issue #52) |
| :--- | :--- | :--- |
| `xiryu-forge explore` CLI, 3 runs, wall / peak RSS | 60.2–60.3 s budget hit (3/3) / 275–375 MiB | 14.77–16.98 s, VERIFIED, 2,746,684 states / 79.7–84.8 MiB |
| `bench_issue1_acceptance.py --only explore --explore aflow_16f_2c`, Rust, 3 runs | 60.8 s median, budget hit (3/3), worker 114 MiB | 18.35 s median (18.13–19.56 s), VERIFIED 2,746,684 states, worker 82.5 MiB |
| CLI without a deadline, 1 run | 224 s, VERIFIED, 2,746,684 states, 863 MiB | — |

The worker's peak RSS is measured with `ru_maxrss` on children, which can include
the parent's memory at fork. The Python run timed out at 60 s in all three
attempts on 16 flags. Its peak RSS of 72.2 MiB therefore covers a partial search.
For the smaller `env_aflow` family, running the same benchmark worker with an
1800 s deadline gave matching verdicts, depths and state counts (one run each [R]).

| Flags | Both backends | Python wall / peak RSS | Rust wall / child peak RSS |
| :--- | :--- | :--- | :--- |
| 11 | VERIFIED, depth null, 68,068 states | 41.71 s / 51.7 MiB | 0.09 s / 28.6 MiB |
| 13 | VERIFIED, depth null, 212,960 states | 156.54 s / 114.3 MiB | 0.49 s / 28.6 MiB |

The next comparison on 2026-12-13 rotated the three Rust builds through all
three positions. Each ran the acceptance benchmark worker three times with
`aflow_16f_2c`, horizon 12, a 60 s deadline and the original 50,000,000-state
limit. All nine runs reported VERIFIED, depth null and 2,746,684 states.
The load increased during these runs on the shared 32-CPU Linux host [R].

| Rust build | Median seconds (range) | Median child peak RSS |
|---|---:|---:|
| Packed keys and compiled tables | 9.20 (3.99–14.96) | 83.7 MiB |
| Plus bitmap | 3.25 (3.05–7.96) | 45.8 MiB |
| Plus fixed assignments | 1.51 (1.47–3.50) | 45.8 MiB |

A longer comparison on the same day used
`benchmarks/bench_issue1_acceptance.py --worker explore aflow_16f_2c` with
a final argument of `5400` seconds for Python and `60` for Rust. Both kept the
50,000,000-state cap. The input matched `tests/test_domain_tv.py::_large_spec()`
byte for byte (149 transitions). All four searches returned VERIFIED with
depth null and 2,746,684 states. The Python run took 2,407.204 s and peaked
at 1,549.3 MiB from a 45.3 MiB baseline. The three Rust runs took a median
2.020 s (2.018–2.044 s), with median peak RSS of 46.0 MiB for the Rust
child and 46.0 MiB for its Python driver [R]. Even the sum of those two
process peaks was below one fifth of the Python-only peak on this input.
The host ran other tests concurrently.

Safety BFS uses one bit per packed key when the resulting bitmap fits in 16 MiB
and costs at most one byte per budgeted state. Otherwise it keeps the hash set.
The frontier still determines traversal order. After frame detection, 140 of
149 transitions on this input test current values and assign every remaining
variable a constant. `FixedStep` checks those guards and writes the packed
successor directly. Other transitions still use the tables or general evaluator.

Phase 1/3: test modules (`tests/run_tests.py -p <module>`, wall time) and the `sql_migration` gate
(`xiryu.py domain check sql_migration`, default sizes); load average 4–17. All modules: every test
ok, skipped=0, in both modes.

| Command | Python | Rust | Rust / Python |
| :--- | ---: | ---: | ---: |
| `test_encoder_differential.py` (18 tests) | 20.5 s | 23.0 s | 1.12 |
| `test_refine.py` (28 tests) | 24.2 s | 28.3 s | 1.17 |
| `test_structure_audit.py` (19 tests) | 13.2 s | 15.6 s | 1.18 |
| `test_domain_tv.py` (39 tests) | 51.1 s | 80.3 s | 1.57 |
| `domain check sql_migration` (gate PASSED both) | 13.2 s | 15.7 s | 1.19 |

The same five commands under load average 31–105 gave the same picture with up to 2× spread
(`c.json`); only the low-load runs are in the table. In these whole-module and whole-gate timings
the Rust mode is 12–57 % **slower** than the pure-Python mode on this host. This audit did not find
out why [R]; the modules spend most of their time in CLI subprocesses and solver / kernel runs, where
each `xiryu.py` process starts its own `xiryu-forge serve` worker, but that was not profiled.


## Item-by-item status

### Design principles

| Item | Status | Evidence |
| :--- | :--- | :--- |
| 1. TCB (`xiryu-kernel` / `xiryu-tt`) isolated, zero external crates | done | `xiryu-forge-rs` is a separate Cargo workspace; nothing under `xiryu-kernel/src` changed in the port PRs #5–#21 (`git diff <merge>^1 <merge> -- xiryu-kernel/` per merge commit; only #18 added `xiryu-kernel/.cargo/config.toml`, a Windows linker stack-size flag). CI asserts `xiryu-kernel` has no dependencies and `xiryu-forge-rs` has no external crates (`ci.yml` "Build and test Rust kernels", Linux and Windows). |
| 1. CI checks the kernel's line count | done | `tests/test_tcb_budget.py` runs in `pr-light`. It caps `main.rs` at 493 lines and `bin/xiryu-tt.rs` at 971, reports Kani lines separately, and detects missing or unbudgeted files (#55). |
| 1. CI checks the protocol boundary (`--protocol` + stdin CNF) | done | `tests/test_kernel_protocol.py`; `--protocol` asserted in `ci.yml` (Windows) and `release.yml`; `xiryu-forge-rs/src/solver.rs` `verify_kernel_protocol`. |
| 2. Path A / Path B in separate crates, no mutual dependency | done | `xiryu-forge-rs/crates/xiryu-decl-xry` (Path A) and `crates/xiryu-decl-semantics` (Path B) each depend only on `crates/xiryu-decl-ir`; asserted by `cargo metadata` in `ci.yml` and `tests/test_rust_declarative_parity.py`. |
| 3. Strangler-Fig with differential gate, `skipped=0` | done | Python stays as the fallback (`XIRYU_NO_RUST_FORGE=1`); CI runs `tests/run_tests.py --fast` in both modes and greps `skipped=0`. Here: 645/645 ok, skipped=0, in both modes (before and after this audit's changes). Parity suites: `tests/test_rust_{forge,declarative,meta,tt_bridge,sql_extract,config_extract,xiryu_cli}_parity.py`. |

### Phase 1: `.xry` compiler, solver runner, 1-step DRAT TV

| Item | Status | Evidence |
| :--- | :--- | :--- |
| Cargo workspace; kernel zero-dep enforced in CI; separate `crates/xiryu-ir`, `xiryu-bmc`, `xiryu-tv` | superseded in part | Keep `xry_parser`, `cnf`, `verify` and `tv` as modules in `xiryu-forge-rs` (#81). Their shared IR needs no independent build or trust boundary. Separate crates would add public interfaces and dependency maintenance without improving the independent Path A and B checks. Those paths retain their separate crates and CI dependency test. |
| `.xry` parser, type check, `_lower_int_cmp`, Tseitin CNF, LTL completeness CNF | done | `src/xry_parser.rs`, `src/cnf.rs` (`build_safety`, `build_ltl_lasso_cnf`, `build_ltl_completeness_cnf`). Measured here: byte-identical DIMACS to `bmc_compiler.py` + `runner._dimacs` on all 3 benchmark specs (15, 14 and 3 phase CNFs, up to 1.5 M clauses). `tests/test_encoder_differential.py`, `tests/test_rust_forge_parity.py::VerifyAndTVParityTest`. |
| Byte-buffer DIMACS writer, SAT model validator, parallel obligation pool | done | `CompiledCnf::to_dimacs_bytes` (`src/cnf.rs`), `validated_model` (`src/solver.rs`, unit test `validated_model_checks_all_conditions`), `run_phases_parallel` with `std::thread::scope` (`src/verify.rs`). |
| 1-step TV: Side B encoder, correspondence check, per-action obligations | done | `src/tv.rs` (`check_correspondence`, `validate_translation`, threads). `tests/test_rust_forge_parity.py::test_tv_parity_pass_fail_and_ltl_fairness`, `test_m1_tv_verifies_obligations_and_init_kernel_rejection`. |
| Acceptance: `test_encoder_differential`, `test_domain_tv`, error-contract tests agree with Python | done | `--fast` (includes `test_encoder_differential`, `test_error_contract`): 645/645 in both modes. `test_domain_tv` (heavy, not in `--fast`): 39/39 ok, skipped=0 in both modes (`tests/run_tests.py -p test_domain_tv.py`, 3 runs each). |
| Acceptance: CNF generation throughput ≥ 5–10× | met | 11.6× / 13.8× / 14.9× (table above, CNF rows). |
| Acceptance: 1-step TV throughput ≥ 5–10× | met on 16-core Linux [R]; [U] on 4-vCPU / macOS / Windows | On 2026-12-18 (see below), alternating 7-repeat A/B runs against `main` @ `cd04f00` cut cold TV by 1.38× on SQL (35.23 → 25.55 ms; warm 29.09 → 19.90 ms, 1.46×) and 1.75× on 16-flag approval flow (167.43 → 95.65 ms; warm 1.97×) under load 27.9 [R], while native `xiryu check --domain cluster` sped up 2.30×. Pure-Python TV was removed in #137 P1b; composing with the 2026-12-14 Python/Rust ratios (4.38–4.55× SQL, 6.18–6.71× approval flow) puts the combined speedup at ~6.0–6.4× (SQL) and ~10.8× (approval flow) [R]. Directly against same-load 1-thread sequential Rust (`XIRYU_FORGE_THREADS=1`), ratios are 4.34× cold / 5.57× warm (SQL) and 7.71× cold (approval flow). Earlier 2026-12-14 figures (protocol 9): 4.4× SQL, 6.2× approval flow. |

#### TV measurement decision (#81)

Measure Python wall time divided by Rust wall time for the same successful validation, including
CaDiCaL and the proof checker for each obligation. This measures the wait for a certified result.
The separate CNF generation benchmark cannot establish that the TV target has been met.

The Python backend solves the obligations one after another. The Rust backend runs them on
`min(8, available CPUs)` threads (`rust_bridge._default_threads`). Both start one CaDiCaL and one
`xiryu-kernel` process per obligation, and one obligation costs about the same in both: on
2026-12-13 a single Rust thread took 585 ms for approval flow and 92.7 ms for SQL, against about
630 ms and 92 ms in Python [R]. The speedup therefore comes from running obligations in parallel. It
depends on the number of obligations, the thread count and the host load.

On 2026-12-12, `python3 benchmarks/bench_issue1_acceptance.py --only tv --repeat 3` on Linux
(32 CPUs, Python 3.13.5, code based on `4669772`) gave these medians. Other checks ran concurrently,
so the timings are indicative [R]. Both backends reported PASS on both inputs.

| Input | Obligations | Python | Rust | Speedup |
|---|---:|---:|---:|---:|
| `sqlm_expand_contract` | 21 | 0.596 s | 0.177 s | 3.4× |
| `aflow_16f_2c` | 152 | 4.045 s | 0.905 s | 4.5× |

Both remain below 5×.

**Where the time goes [R].** A separate profile used the same TV benchmark inputs on that host
with `XIRYU_FORGE_THREADS=1` to avoid overlapping obligations. Each of three rounds rotated the
order of Python, Rust with its usual 5 ms child polling interval, and a temporary Rust build setting
the interval to 1 ms. Each run used a fresh process. All 18 runs passed with CaDiCaL and kernel
proof checks enabled. These single-worker measurements diagnose costs outside the parallel
acceptance benchmark.

| Input | Backend | Total ms | Encoding ms | CaDiCaL ms | Kernel ms | Both tools / total |
|---|---|---:|---:|---:|---:|---:|
| `sqlm_expand_contract` | Python | 676 | 20.8 | 159 | 450 | 92% |
| | Rust, 5 ms | 771 | 1.9 | 199 | 510 | 91% |
| | Rust, 1 ms | 665 | 2.0 | 140 | 452 | 90% |
| `aflow_16f_2c` | Python | 4210 | 130.2 | 1133 | 2748 | 91% |
| | Rust, 5 ms | 4874 | 12.4 | 1331 | 3229 | 95% |
| | Rust, 1 ms | 4412 | 12.4 | 1073 | 3004 | 93% |

Each column gives the median of three runs, including the per-run ratio in the last column.
Encoding approximates Python time in `_solve_obligation_ex` outside `_solve_and_certify` and Rust
time through CNF construction in `run_one_obligation`. Tool times sum wall time per invocation
(Python `_run_tool` excluding protocol probes, Rust command creation through
`wait_child_cancellable`). They include startup, I/O, scheduling and waiting. Totals also include
DIMACS writing, setup and other overhead.

The kernel call dominates both inputs. Reducing the poll interval coincided with 14% and 9%
lower Rust median totals, respectively, but about four times as many sleeps. Sleep overlaps
child work. Concurrent load and overlapping run times make the benefit uncertain.

#### Child process wait timing on 2026-12-13

The Rust wait loop now starts at 0.2 ms and doubles up to the previous 5 ms
interval. It still checks for cancellation before polling and after joining.
The solver, kernel and proof checks are unchanged.

Three rounds rotated Python and both Rust builds on the same 32-CPU Linux
host with Python 3.13.5. The acceptance workers used normal parallelism,
including both tools. All 18 runs passed. These are medians [R].

| Input | Python | Rust fixed 5 ms | Rust 0.2–5 ms | Python / new Rust |
|---|---:|---:|---:|---:|
| `sqlm_expand_contract` | 88.8 ms | 51.1 ms | 28.3 ms | 3.14× |
| `aflow_16f_2c` | 583.1 ms | 253.8 ms | 154.9 ms | 3.76× |

A separate run of `bench_issue1_acceptance.py --only tv --repeat 3` during
other work gave 2.4× for SQL and 3.1× for approval flow. Both measurements
fall short of 5×. In a separate cancellation probe using a sleeping child
and a cancellation request 10 ms after startup, all 31 runs per build
reported cancellation. Median total time was 12.2 ms before and 14.8 ms
after. The 5 ms cap bounds the requested sleep. Scheduling can add latency.

#### Solver output and TV timing on 2026-12-13

The Rust backend sets `CADICAL_QUIET=1` for the CaDiCaL child unless the caller
has supplied a value. This saves formatting and reading statistics on every
query. The solver arguments, SAT model validation and kernel checks are
unchanged. Paired runs of the 173 TV queries and 15 queries from the refinement
example with CaDiCaL 2.1.3 gave identical exit codes, status and model lines,
stderr and proof files. Solver stdout fell from 989,336 to 3,046 bytes across
187 UNSAT answers and one SAT answer.

A wrapper that limits conflicts can trigger a solver error with empty stderr.
With `cadical -c 0`, `solve_cnf_batch` still exited 2. The diagnostic ended in
`c UNKNOWN` instead of the previous last line, `c exit 0`. Set
`CADICAL_QUIET=0` to retain the previous verbosity.

Six rounds rotated Python and the two Rust builds through all three positions
on the shared 32-CPU Linux host with Python 3.13.5. The acceptance TV workers
used normal parallelism, including the solver and kernel. All 36 runs passed.
These are medians in milliseconds [R]. Child CPU sums user and system time
for the Rust worker and its descendants.

| Input | Python wall | Rust wall before | Rust wall after | Child CPU before | Child CPU after |
|---|---:|---:|---:|---:|---:|
| `sqlm_expand_contract` | 241.46 | 60.77 | 56.55 | 267.68 | 231.57 |
| `aflow_16f_2c` | 1,323.68 | 275.12 | 245.26 | 1,470.46 | 1,254.23 |

After the fast suites finished, `bench_issue1_acceptance.py --only tv,tests
--tests test_refine.py --repeat 3` measured the updated backend while a long
Python exploration continued. Median SQL time fell from 177.70 ms in Python
to 43.62 ms in Rust (21 obligations, 4.07×). Approval flow went from
1,153.09 ms to 219.71 ms (152 obligations, 5.25×). Only approval flow reached
the 5× lower bound [R].

#### Short child polling and alternating runs on 2026-12-13

On the captured approval-flow CNFs, one CaDiCaL run took 1.10 ms (0.33 ms of
it process start) and one kernel check 1.26 ms (0.66 ms start), run one after
another. With the 0.2 ms doubling wait, a child that exited at 1.1 ms was
noticed at 1.4 ms. The wait loop now polls every 50 µs during the first 5 ms
of a child and then continues with the 0.2 ms to 5 ms back-off. The solver,
kernel and proof checks are unchanged, and cancellation is still checked
before every poll.

Eight rounds rotated Python, the previous build and the new build through the
acceptance TV worker on the shared 32-CPU host (load average 24–27). All runs
passed. Medians in milliseconds [R]:

| Input | Python | Rust before | Rust after | Python / after |
|---|---:|---:|---:|---:|
| `sqlm_expand_contract` | 131.8 | 33.4 (30.3–36.8) | 29.5 (27.5–31.9) | 4.47× |
| `aflow_16f_2c` | 844.8 | 160.4 (150.7–168.8) | 146.7 (142.7–155.0) | 5.76× |

A cancellation probe ran CaDiCaL replaced by a sleeping script through
`solve_and_certify` and requested cancellation 3, 10 or 30 ms after start,
31 times per build and delay. Every run reported cancellation. The median
time from the request to the return was 2.3–2.8 ms for both builds at 10 and
30 ms. At 3 ms it fell from 1.05–1.11 ms to 0.53–0.57 ms.

Afterwards the benchmark ran the two modes alternately:
`bench_issue1_acceptance.py --only tv --repeat 6` (load average 16–18) gave
SQL 95 ms (92–97) in Python and 23 ms (22–24) in Rust, 4.1×, and approval
flow 617 ms (607–745) and 115 ms (112–122), 5.4×. SQL stays below 5× [R]:
with 21 obligations on 8 threads and per-process fixed costs (protocol
checks, worker start, correspondence check), the Rust time cannot fall much
below the time of three obligations in a row.

#### AST DAG request encoding (forge protocol 9) on 2026-12-14

Before the change, building and decoding the request took a visible share of a
TV run: Python serialized every AST as a separate tree (178 kB for SQL, 879 kB
for the 16-flag approval flow), and the worker parsed and decoded all of it.
Protocol 9 sends each spec / semantics object with one hash-consed
`ast_nodes` table, so a shared subtree is sent once. The TV payloads shrink to
30 kB and 51 kB. The worker expands the table into the same trees as before,
so the CNF, the obligations and the kernel checks are unchanged.

`bench_issue1_acceptance.py --only tv,refine-cli --repeat 5` ran three times
for the previous build (c8f536b) and three times for the new build,
alternating builds. Each cell is the median of the 15 runs, with min–max.
Speedups are Python / Rust medians from the same runs. Times are in ms:

| Load average | Input | Rust before | Rust after | Speedup before | Speedup after |
|---|---|---:|---:|---:|---:|
| 8–11 | `sqlm_expand_contract` | 20.5 (19.7–21.7) | 17.8 (17.0–18.5) | 3.82× | 4.38× |
| 8–11 | `aflow_16f_2c` | 101.2 (99.6–108.7) | 85.0 (83.2–88.8) | 5.18× | 6.18× |
| 14–22 [R] | `sqlm_expand_contract` | 27.8 (23.2–44.0) | 29.0 (22.6–40.3) | 3.87× | 4.55× |
| 14–22 [R] | `aflow_16f_2c` | 149.1 (123.5–210.6) | 124.5 (109.0–218.9) | 5.56× | 6.71× |

The second load level comes from a concurrent `tests/run_tests.py --fast`.
There the SQL Rust medians do not differ (the ranges overlap), and the SQL
speedup moved with the Python side. The native `refine` CLI does not use the
forge request; its native / Python ratio stayed 0.057–0.079 for both builds.
SQL is still below 5× [R].

#### Zero-thread `poll(2)` child wait, DAG memoization and 16-thread default on 2026-12-18

Every obligation is still solved individually by CaDiCaL (`--no-binary`) and
DRAT-certified via stdin by the untouched `xiryu-kernel` binary (identical
obligation counts and CNF sizes: `sqlm_expand_contract` 21 obligations, mean
223 vars / 617 clauses; `aflow_16f_2c` 152 obligations, mean 206 vars / 643
clauses). Four TCB-preserving bottlenecks were removed:

1. **Zero-thread Unix child multiplexing (`xiryu-forge-rs/src/solver.rs`)**:
   previously `wait_child_cancellable_pred` spawned 2–3 helper OS threads per
   child (5 thread spawns per obligation — 760 per 152-obligation TV run) and
   polled exit status every 50 µs. On Linux/macOS/BSD it now multiplexes
   non-blocking `stdin`/`stdout`/`stderr` in the calling worker thread with
   `poll(2)` (2 ms cancellation timeout, immediate wakeup on pipe EOF), and
   `TempDirGuard::drop` unlinks known files before falling back to
   `remove_dir_all`. Windows and other targets keep the scoped-thread fallback.
2. **End-to-end DAG sharing and cached decoding**: `xiryu-forge-rs/src/spec_ir.rs`
   now hash-conses `ast_nodes` (24,005 → 674 nodes on `aflow_16f_2c`),
   `xiryu-forge/domain_tv.py::_ExprReader` interns canonical `BExpr` tuples,
   `domain_tv.py::check_correspondence` and `rust_bridge.py` (`_ast_to_dag` /
   `_bexpr_to_dag`) memoize visited Python object IDs (cutting Python
   correspondence + serialization on `aflow_16f_2c` from ~24.5 ms to ~2.0 ms),
   and `cnf.rs` / `tv.rs` cache decoded `ast_nodes` entries while preserving
   exact `MAX_AST_DEPTH` and `MAX_AST_EXPANDED_BYTES` checks.
3. **Zero-clone TV jobs and fast DIMACS writer (`src/tv.rs`, `src/cnf.rs`)**:
   `TvJob` borrows transition ASTs / `BExpr` references, 1-layer and 2-layer
   one-hot domain clauses are built once per `validate_translation` call instead
   of per obligation, and `CompiledCnf::to_dimacs_bytes` formats `i32` literals
   directly into the byte buffer without `core::fmt`.
4. **Default thread cap raised to `min(16, CPUs)`**: with helper-thread
   explosion removed, scaling no longer degrades at 16 threads. Default worker
   threads were raised from `min(8, CPUs)` to `min(16, CPUs)` in
   `rust_bridge.py::_default_threads`, `xiryu-forge-rs/src/main.rs`,
   `src/cli/refine_cmd.rs`, and `src/cli/mod.rs` (where `check_solver` had
   previously hardcoded `threads: 1`, leaving native `xiryu check --domain` TV
   single-threaded).

Alternating 7-repeat A/B runs on the 32-vCPU (16 physical cores, AMD Ryzen 9
9955HX) Linux host comparing `main` @ `cd04f00` ("Before") against this branch
("After"), both with release builds of `xiryu-kernel` and `xiryu-forge-rs` and
CaDiCaL 2.1.3 under concurrent swarm load (load average 27.9 [R]). Times are
medians in milliseconds (min–max):

| Workload | Mode | Before (`cd04f00`) | After | Before / After |
|---|---|---:|---:|---:|
| `sqlm_expand_contract` (21 obs) | cold `validate_translation` (default threads) | 35.23 (29.98–41.51) | 25.55 (22.82–52.43) | 1.38× |
| `sqlm_expand_contract` (21 obs) | warm worker (default threads) | 29.09 (26.56–34.12) | 19.90 (18.43–30.36) | 1.46× |
| `sqlm_expand_contract` (21 obs) | cold 1-thread (`XIRYU_FORGE_THREADS=1`) | 110.79 (103.13–113.25) | 98.21 (95.05–131.40) | 1.13× |
| `aflow_16f_2c` (152 obs) | cold `validate_translation` (default threads) | 167.43 (151.84–231.05) | 95.65 (88.39–114.67) | 1.75× |
| `aflow_16f_2c` (152 obs) | warm worker (default threads) | 330.99 (204.13–440.96) | 167.78 (107.68–217.64) | 1.97× |
| `aflow_16f_2c` (152 obs) | cold 1-thread (`XIRYU_FORGE_THREADS=1`) | 737.53 (671.76–957.11) | 688.52 (611.71–878.63) | 1.07× |
| `xiryu check --domain cluster` (safe) | native CLI | 192.18 (171.70–206.46) | 83.69 (63.85–111.61) | 2.30× |
| `xiryu domain check cluster` | native CLI gate | 797.66 (602.87–839.68) | 528.51 (473.89–573.51) | 1.51× |

Pure-Python TV was deleted in #137 P1b (`293338cf`), so a direct Python-vs-Rust
A/B on the same revision is no longer possible. Against the same-load 1-thread
sequential baseline on `cd04f00`, default parallel TV achieves **4.34×** cold
/ **5.57×** warm on SQL (`110.79 / 25.55`, `110.79 / 19.90`) and **7.71×** cold
on approval flow (`737.53 / 95.65`). Composing the 2026-12-14 pre-#137
Python-vs-Rust ratios (4.38–4.55× SQL, 6.18–6.71× approval flow) with the
1.38× / 1.75× alternating improvement above gives an estimated **~6.0× cold
(~6.4× warm) on SQL** and **~10.8× cold on approval flow** [R] — clearing the
5–10× target on both workloads on a 16-core host. Remaining per-obligation time
is dominated by OS process creation and startup of `cadical` (~1.16 ms) and
`xiryu-kernel` (~1.27 ms); keeping each obligation isolated and independently
certified by the untouched TCB binary sets that floor.

## Post-#137 phase summary (2026-12-18)

| Phase | Current status | Notes |
| :--- | :--- | :--- |
| Design principles (TCB isolation, line budget, `--protocol` + stdin CNF, Path A/B crate split) | **done** | Enforced in CI (`test_tcb_budget.py`, `test_kernel_protocol.py`, `cargo metadata`). |
| Phase 1 (`.xry` parser/CNF, solver runner, 1-step DRAT TV) | **done** (5–10× TV met on 16-core Linux [R]; [U] on 4-vCPU / macOS / Windows) | Rust is canonical (#137); 2026-12-18 TV optimizations push both SQL (~6.0×) and approval flow (~10.8×) into/past 5–10× without touching `xiryu-kernel`. |
| Phase 2 (explicit-state search, bit-packed states, 16-flag case) | **done** (partial for >64-bit states) | 16-flag case verified in 1.51–2.02 s and 46 MiB (< 1/5 Python memory); >64-bit / >64-value domains fall back to `Vec<usize>`. |
| Phase 3 (`structure` and `refine`) | **done** | Both native in `xiryu` (#53); Python implementations deleted in #137 P2b/P2c; native/Python CLI ratio 0.026. |
| Phase 4 (declarative TOML DSFL engine and `meta`) | **done** | All declarative templates/gates and `meta` run natively without Python; Python implementations deleted in #137 P2b. |
| Phase 5 (`tt_bridge` proof bridge, Windows native, DSFL gate) | **done** (`domain_engine.py` gate superseded by #54) | Native `prove` (`xiryu-tt`), Linux/macOS/Windows single-archive releases published (`v0.3.3`–`v0.3.5`); Python DSFLs stay in `xiryu-forge/delegate.py` + `domain_engine.py` (#54). |
| Phase 6 (SQL/config extractors, unified `xiryu` CLI, Python-free installers) | **done** (delegated boundary settled by #54/#137) | SQL and config extractors native in Rust; `install.sh` / `install.ps1` Python-free; delegated Python surface pinned by README `cli-coverage` and `tests/test_cli_coverage.py`. |

### Phase 2: explicit-state search

| Item | Status | Evidence |
| :--- | :--- | :--- |
| Bit-packed state (`u64` / `[u64; N]`) for bool / enum / int / pool / queue / bag | partial (Issue #52) | `src/explore.rs` `Layout` / `PackedSpace`: one `u64` per state (`ceil(log2 n)` bits per variable) when every domain has 1..=64 values and the fields fit in 64 bits; otherwise the `Vec<usize>` space runs (no `[u64; N]`). Unit tests `layout_boundary_falls_back_instead_of_truncating`, `packed_space_matches_vec_space_on_random_semantics`; `tests/test_rust_forge_parity.py::test_packed_states_match_python_on_aflow_and_past_64_bits`. |
| Flat / bytecode expression evaluator and component-split `_models` | partial (Issue #52) | Each transition's top-level conjuncts are tabulated once over the cur variables they read (`compile_trans`); frame conjuncts become a bit copy. The packed path calls `subst` / `models` per state when a table exceeds 4,096 entries or a conjunct retains a non-atomic expression (then for that state and transition); `init` / `assume` / `bad` / fairness, still go through `subst` / `models` / `eval_b` on the `BExpr` tree (not a bytecode evaluator). |
| Bounded / unbounded BFS and non-recursive Tarjan Fair-SCC | done | `safety_bfs`, `tarjan_sccs`, `check_fair_scc`, `explore_ltl` in `src/explore.rs`; `tests/test_rust_forge_parity.py::ExplicitExploreParityTest`. |
| Acceptance: `16 flags + 2×0..10 counters` finishes in seconds, not at the 60 s limit | met on the measured input [R], 18.35 s median initially and 1.51 s after bitmap and fixed assignments. Original audit evidence at right | Spec = `tests/test_domain_tv.py::_large_spec()` (horizon 12, 149 transitions). With the 60 s deadline both Python and Rust stop at the budget (3/3 runs each). With a 600 s deadline Rust finished once: VERIFIED, 2,746,684 states, 354 s, 860 MiB peak (one run, load average 31–55 [R]). For the 13-flag variant (212,960 states) Rust takes 8.5 s and Python hits 60 s. |
| Acceptance: memory ≤ 1/5 | met for 16 flags, missed for 11 flags [R] | The 16-flag comparison above measured 46.0 MiB for the Rust worker and 1,549.3 MiB for Python. On the original smaller case (11 flags, 68,068 states): Python process grew by 22 MiB (29 → 51 MiB peak); the Rust `xiryu-forge serve` worker peaked at 29 MiB (whole process, idle worker ≈ 5–7 MiB). The small-case comparison is sensitive to `ru_maxrss` granularity and the idle-worker baseline. |

### Phase 3: `structure` and `refine`

**Issue #53 update.** The native CLI now handles `.xry` and declarative DSFL
inputs for both commands. `src/cli/structure_audit.rs` builds the audit queries
and assembles the verdicts. `src/cli/refine_cmd.rs` parses the mapping and replays
witnesses for safety, ranking, enabledness and liveness. Both paths use one-step
translation validation on declarative inputs. A Python DSFL still takes the
Python gate in `structure --domain`, and is not an accepted input for `refine`.
See `tests/test_rust_refine_parity.py`, `tests/test_structure_audit.py` and
`tests/archive_e2e.py`.

`bench_issue1_acceptance.py --only refine-cli --repeat 6` alternates the
native command and the Python CLI with the pure Python backend on
`examples/refine/{design.xry,requirements.xry,map.txt}`. Both must print
`REFINES` and exit 0. On 2026-12-13 (load average 16–18) the medians were
0.008 s (0.008–0.010) for the native command and 0.319 s (0.316–0.327) for the
Python CLI with the pure Python backend, a native / pure Python ratio of 0.026.
A separate six-round rotation under load average 24 gave 10.9 ms for the
native command, 411.5 ms for the Python CLI with the pure Python backend and
381.7 ms with Rust acceleration: native / pure Python 0.026, native / Python
CLI with Rust acceleration 0.0286 [R]. An
earlier run on a heavily loaded host had given 0.116 s, 1.865 s and 1.899 s. The original acceptance benchmark runs
`test_refine.py` through the Python API and Python CLI with each backend.
Three runs of `bench_issue1_acceptance.py --only tests --tests test_refine.py`
gave medians of 98.119 s for Python and 133.046 s for the Rust backend
(28 tests, no skips). The ratio of 1.36 misses the 0.20 goal. Other builds
and suites ran concurrently [R]. This benchmark remains separate from the
native CLI comparison.

On 2026-12-13 the same `test_refine.py` benchmark ran three times per backend
before and after changing the child wait loop. The Linux host had 32 CPUs,
Python 3.13.5 and concurrent tests. Each run covered 28 tests. Times below
are medians in seconds with the range across runs [R].

| Wait interval | Python | Rust | Rust / Python |
|---|---:|---:|---:|
| Fixed 5 ms | 74.042 (72.093–84.436) | 65.504 (55.243–94.131) | 0.885 |
| 0.2 ms doubling to 5 ms | 69.016 (52.896–93.625) | 44.476 (38.273–62.467) | 0.644 |

The two ranges for Rust overlap. The load varied between runs and the
0.20 target remains unmet. A separate check alternated six calls per build
to `python3 xiryu.py refine` on the above example using the Rust backend.
All twelve returned REFINES with exit 0. The median fell from 0.299 to 0.276 s.
The later rotation above measured 0.382 s for this command under higher load [R].

After suppressing solver statistics, the three-run acceptance measurement
described above took 23.432 s in Python (23.271–23.681 s) and 19.792 s in
Rust (19.734–19.903 s). The ratio of 0.845 misses the 0.20 target [R].
A separate comparison alternated the order of the two Rust builds over three
pairs of `tests/run_tests.py -p test_refine.py` runs. The median went from
20.224 to 19.478 s with 28 tests passing and no skips throughout. Load
varied during the comparison [R].

On 2026-12-13, after the polling change, three alternating runs gave 30.511 s
in Python (30.366–43.867 s) and 28.602 s in Rust (28.327–36.247 s), 0.94, under
load average 16–26. Before the change, three runs under load average 7–8 gave
23.895 s and 20.315 s (0.85) [R].

**#53 metric.** #53 replaced the `test_refine` criterion with the native /
Python CLI ratio of `refine-cli` above, measured on the fixed example with
alternating runs. The `test_refine` ratio is kept as a reference value. `test_finite_state_oracle` dominated the module's wall time. In one
`run_tests.py -p test_refine.py` run per mode, the test itself took 24.10 s in
Python and 19.78 s in Rust, and the runner's elapsed time for all 28 tests
(run in parallel) printed the same values; the next test took 3.3 s. In a
separate profile of this test on four CPUs, the two passes of its independent
Python oracle took 14.8 s in both modes and computing decisions took 7.8 s in
Python and 3.75 s in Rust. The oracle is 65 % of oracle plus decisions in
Python and 80 % in Rust, and 61 % and 75 % of the test times above, which
come from those separate `run_tests.py` runs. A model with only these
two parts estimates that, even with decisions taking no time in Rust, the
ratio could not fall below 14.8 / (14.8 + 7.8) ≈ 0.65. This is an estimate
from this profile, not a strict bound on the measured module time, but it
indicates that 0.20 is out of reach with the current measurement while the
oracle stays in the module [R]. The oracle stays: it is the independent check of the
decisions.

The 608-pair `test_finite_state_oracle` determined the module's wall time in
a separate profile before the change. On four CPUs this one test took
35.42 s [R]. The 1,216 calls to its independent Python oracle took 25.67 s.
Computing decisions took 9.62 s, including 8.61 s for the 608 Rust worker
requests. Both oracle passes remain in the benchmark.

Original Phase 3 audit before #53:

| Item | Status | Evidence |
| :--- | :--- | :--- |
| 6-pillar structure audit in Rust, thread-parallel | partial | `src/structure.rs`: `solve_cnf_batch` (parallel CaDiCaL + kernel) and `structure_bfs` (BFS + iterative Tarjan, trap / deadlock summaries). The pillars' CNF generation and verdict assembly remain in `xiryu-forge/structure_audit.py` (2,791 lines), which calls those two RPCs. |
| Stuttering refinement and counterexample replay in Rust | partial | `src/refine.rs` compiles and solves all 1-step obligations; `xiryu-forge/refine.py` still parses the mapping, replays every SAT witness and formats output. |
| Acceptance: `test_structure_audit`, `test_refine` all pass | done | Both are in `--fast`: 645/645 in both modes. Also run alone: `test_structure_audit.py` 19/19 and `test_refine.py` 28/28 ok, skipped=0, in both modes (3 runs each). |
| Acceptance: `test_refine` time ≤ 1/5 | replaced (#53); reference value | Replaced by the native / Python CLI `refine` ratio, 0.026 on 2026-12-13 (`--only refine-cli --repeat 6`). In a profile, the independent oracle took 65–80 % of oracle plus decisions, which puts the ratio at about 0.65 or more (an estimate, not a strict bound; see "#53 metric" above). On 2026-12-13: 0.85 under load average 7–8 and 0.94 under 16–26 [R]. Audit: `tests/run_tests.py -p test_refine.py`, 28/28 ok, skipped=0 in both modes: Python 24.2 s, Rust 28.3 s (Rust/Python 1.17; load average 4–14, spread < 5 %). An earlier run under load average 50–105 gave 109.5 s vs 92.0 s with a 2× spread [R]; even its most Rust-favourable pairing (44.5 s vs 109.5 s, 0.41) is above 1/5. |
| (CLI) native `xiryu refine` / `xiryu structure` | not done | The native binary delegates both to `xiryu.py` (README cli-coverage table, `tests/test_cli_coverage.py`). Follow-up B. |

### Phase 4: declarative TOML DSFL engine and `meta`

| Item | Status | Evidence |
| :--- | :--- | :--- |
| TOML schema validation, α-renaming macro expansion, `.dsl` parser | done | `crates/xiryu-decl-ir` (zero-dep TOML parser, schema, expr, parser). `tests/test_rust_declarative_parity.py`. |
| Path A / Path B crates separated by the Cargo graph | done | See principle 2. |
| Thread-parallel `.xry` / `.dsl` mutation audit | done | `src/xry_meta.rs`, `src/decl_meta.rs`, `src/meta_common.rs`; `tests/test_rust_meta_parity.py` (13 tests). |
| Acceptance: 6 built-in templates + bundled TOML gates pass | done | CI job "All 11 DSFL Domain Gates" (`ci.yml`, via `xiryu.py` with `XIRYU_REQUIRE_RUST_FORGE=1`). Here, with the **native** binary, outside the checkout, `python`/`python3` on PATH replaced by stubs that exit 99: `xiryu domain check` gave exit 0 "Declarative gate PASSED" for `workflow` (7/7 examples), `state_machine` (5/5), `protocol` (5/5), `cluster` (10/10), `config_policy` (10/10), `db_migration` (6/6), `order_flow.toml` (5/5), `peterson_dsl.toml` (4/4), `approval_declarative.toml` (5/5); 0.2–2.5 s each. |
| Acceptance: standard declarative DSFL runs without Python | done | Same run as above; plus `check --domain cluster` safe → 0 VERIFIED, unsafe → 1 VIOLATION without Python (here and in the extended release smoke). `tests/test_rust_xiryu_cli_parity.py::test_standalone_binary_runs_with_zero_python` (empty PATH). |

### Phase 5: proof bridge, DSFL gate runner, native Windows

| Item | Status | Evidence |
| :--- | :--- | :--- |
| `NatRec` proof synthesis (`tt_bridge.py`) in Rust | done | `src/tt_bridge.rs`; `tests/test_rust_tt_bridge_parity.py` (8 tests). Native `xiryu prove --equiv ... --domain workflow` gives QED without Python (here and in the extended release smoke). |
| `domain_engine.py` gate runner, HMAC cache, determinism probes in Rust; drop `os.fork` / `RLIMIT_AS` / `killpg` / `ldd` | superseded | #54 adopts option (a) following #27 / PR #38. Python DSFLs such as `sql_migration` still need Python workers. Keeping the gate, HMAC cache validation and determinism probes in `xiryu-forge/domain_engine.py` (5,996 lines when recounted for #76) preserves one implementation of the worker and cache rules across platforms. The native CLI delegates to `xiryu.py` as tested by `tests/test_cli_coverage.py`. PR #18 supplies Windows support. |
| Native Windows (`x86_64-pc-windows-msvc`) in CI and Release | done | `ci.yml` jobs `verify-windows` and `full-suite-windows` (on push to `main` and dispatch from PR #68; dispatch (QA) only since the QA-tier change, not on PRs or `main` pushes; `full-suite-windows` run 48613370594 on 2026-12-10: rust and python modes success); `release.yml` `windows-x86_64`. |
| Acceptance: core + declarative DSFL + proof bridge native on Linux / macOS / Windows | met at smoke level on macOS [R] | Linux: CI. Windows: `verify-windows` runs `tests/test_rust_xiryu_cli_parity.py` (native `check --domain workflow` and `prove` with empty PATH), `test_prove.py`, `test_tt_bridge.py`. macOS: before this audit only `xiryu check` on a `.xry` in the darwin-aarch64 release smoke; with the smoke extended here, Release run 48802280480 (commit `465caa3`) passed it on darwin-aarch64, windows-x86_64, linux-aarch64 and linux-x86_64 (1 run each). [R] On macOS this is a smoke (a few commands), not a test suite. The former Intel Mac archive was not run during the audit. PR #63 later added Rosetta 2 coverage and PR #72 reduced its phase C checks. The current Apple Silicon test job `full-suite-macos` runs at QA only (`workflow_dispatch`). |

### Phase 6: extractors, CLI, installers

| Item | Status | Evidence |
| :--- | :--- | :--- |
| PostgreSQL / MySQL fail-closed DDL extractor in Rust, 55 regression tests | done | `src/sql_extract/`; `tests/test_sql_extract.py` has 55 tests; 53 go through `extract_sql_migration` (directly or via `_assert_sql_fails`), which delegates to Rust under `XIRYU_REQUIRE_RUST_FORGE=1`, 1 runs the CLI, 1 does neither; `tests/test_rust_sql_extract_parity.py`. The 55 tests were not rewritten as Rust unit tests (10 Rust unit tests in `src/sql_extract/mod.rs`). |
| Compose / Kubernetes / Terraform extractor in Rust | done | `src/config_extract/`; `tests/test_rust_config_extract_parity.py`. |
| `forge`, `domain new`, every CLI argument and exit code in one `xiryu` binary | partial | Native: `check` (`.xry`, declarative), `meta`, `forge`, `prove`, `domain list/check/verify/init/extract/sql-extract/new --declarative`. After #53, `refine` and `structure` are native on `.xry` and declarative inputs. After #137, `check --json/--json-out`, `trace check`, `conformance`, `distinguish`, `test plan`, `test triage`, `test diagnose`, `test rank` (its source review is Python) and configuration `guard` packs are native too. After #375 Phase 2, SQL `guard` packs (`postgres`, `mysql`, and custom `sql_migration` packs) are native too (two isolated Rust lowering paths + 1-step DRAT TV + DRAT-certified BMC). Delegated to `xiryu-forge/delegate.py`: `trace refine` / `attest`, `test source` / `mutate`, and supported Python DSFL commands (#54). README cli-coverage table, enforced by `tests/test_cli_coverage.py`. Known argument differences: #39. |
| `install.sh` / `install.ps1` without Python | done | `install.sh` (POSIX sh + awk + sha256 tool), `install.ps1`; `tests/test_install.py` runs with `python3` / `python` / `cargo` poisoned on PATH; `ci.yml` runs `install.ps1` on Windows. |

### Kickoff steps

| Item | Status | Evidence |
| :--- | :--- | :--- |
| 1. Baseline benchmark script (gate, 16-flag TV, `test_encoder_differential`, `test_refine`, `structure`; wall time and process-spawn counts) | partial → mostly done here | `benchmarks/bench_rust_forge.py` (PR #5/#6) + `benchmarks/bench_issue1_acceptance.py` (this audit). Process-spawn counts are not measured. |
| 2. Workspace boundary, TCB gate, JSON/CLI bridge | done | `xiryu-forge/rust_bridge.py` (NDJSON `xiryu-forge serve`, protocol line check), CI checks of principle 1. |
| 3. Port `bmc_compiler` + `domain_tv` CNF first with 100 % differential match | done | PR #5; byte-identical DIMACS measured here. |


## What this audit added

- `benchmarks/bench_issue1_acceptance.py`: the measurements above. Kickoff step 1 of the Issue asked
  for a script that times the `sql_migration` gate, the 16-flag TV, `test_encoder_differential`,
  `test_refine` and `structure`; `benchmarks/bench_rust_forge.py` (PR #5/#6) covered the gate and
  `structure` but not the other three. Process-spawn counts are still not measured.
- `xiryu-forge-rs/examples/cnf_throughput.rs`: times CNF generation alone in Rust (parse + every
  phase CNF + DIMACS bytes, no solver), and dumps the DIMACS so the benchmark can check it is
  byte-identical to Python's. It is a cargo example, not part of the `xiryu` / `xiryu-forge` binaries.
- `packaging/package_release.py smoke` (run by `release.yml` on every release platform that can
  execute, including darwin-aarch64; on pull requests too at the time, but `release.yml` no longer runs on pull
  requests, see [ci.en.md](ci.en.md)) now also runs, with no Python on PATH and
  outside any checkout: `check --domain cluster` on a safe (exit 0, VERIFIED) and an unsafe
  (exit 1, VIOLATION) rolling-deploy spec, `domain check cluster` (gate PASSED), and
  `prove --equiv ... --domain workflow` (QED). With the bundled `xiryu-tt` removed, `prove` must exit 2.
  Before, the macOS release smoke ran only `xiryu check` on a `.xry`, so there was no macOS evidence
  for the declarative DSFL or the proof bridge (Phase 5 acceptance).
- README.md / README.ja.md: the `refine` / `structure` rows said "Rust port planned in Issue #1
  Phase 3". Phase 3 (PR #6) is merged and moved their SAT batches and explicit search into
  `xiryu-forge`, but the commands themselves still run in `xiryu.py`. The rows now say that.

## Not checked

- [U] macOS and Windows numbers; any number on a 4-vCPU runner like the Issue's.
- [U] Process-spawn counts per gate run (Kickoff step 1).
- [U] The full (non-`--fast`) test suite was not run here. The scheduled CI run 48613370594 on `main`
  (2026-12-10) passed Full Test Suite (Linux) and Full Windows Test Suite (rust and python modes).
- [U] At the time of this audit, CI cross-built the Intel Mac binaries without running them.
  PR #63 added smoke and archive E2E runs under Rosetta 2 on Apple Silicon. Those runs did
  not test Intel hardware. Current macOS releases target Apple Silicon only.
- The extended release smoke passed once on darwin-aarch64, linux-aarch64, linux-x86_64 and
  windows-x86_64 (Release run 48802280480, commit `465caa3`).
