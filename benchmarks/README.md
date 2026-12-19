# Declarative BMC stage costs

Use this Linux checkout benchmark to find where a larger state space or a
longer horizon starts to cost time or hit limits. It requires Python 3.11+,
readable procfs, Rust, Git and CaDiCaL on PATH or in `XIRYU_CADICAL`.
Run from the repository root and rebuild after changing sources.

```sh
(cd xiryu-kernel && cargo build --release)
(cd xiryu-forge-rs && cargo build --release --example stage_cost)
python3 -B benchmarks/stage_cost.py
```

The default emits two UTF-8 JSON lines and exits 0. Look for `result=OK`,
`stages.tv.status=PASS`, and agreement between BMC and exploration on
`VERIFIED` for the safe model and `VIOLATION` at depth 2 for the unsafe model.

## Manual sweep

```sh
python3 -B benchmarks/stage_cost.py --sizes 3 6 10 --depths 0 2 5 \
  --trials 2 --jobs 2 --seed 197 --timeout 30 --max-states 100000 > /tmp/cost.jsonl
```

This emits 36 rows. Keep all rows when comparing configurations. Group by
size, depth and case. Report counts of timeouts and limits alongside timing
distributions. Increase one dimension at a time. A size of n (2–32) gives
n initially false bits and n actions that each set one bit. The safe pair
of guards prevents x0 and x1 from both becoming true. The unsafe case drops
the guard on put1, so put0 then put1 violates the property. Both cases are
bounded-safe at depths 0 and 1. The requested depth (0–64) is an upper bound.
BMC and BFS can stop early on a violation.

The seed shuffles action order, fixed across cases, depths and trials for
a given size. Cases alternate execution order between trials. Import
`generate(size, depth, seed, unsafe)` from `stage_cost.py` to reproduce the
DSL text and compare its UTF-8 SHA-256 with `model_sha256`.

## Checking the counts

For this generated family, the runner checks completed TV and BMC call
counts before accepting an `OK` or `LIMIT` row. TV checks Init, Assume and
Bad, plus one transition per bit at positive depths. BMC includes one SAT
sanity check. Each safe depth requires a proof. For the unsafe model at
depth two or greater, depths zero and one require proofs and later queries
can produce witnesses. Parallel work may extend beyond the first witness.

At depth k, each reached state is a subset of at most k bits. A completed
safe search must visit all such subsets except those containing both x0
and x1. The unsafe search stops on the first forbidden pair, after visiting
all singletons. Its count is bounded by the end of layer two. A cutoff is
inconsistent if even the upper bound fits the state budget. An inconsistent
row keeps its measured verdicts and adds `accounting_error` with result
`ERROR`. The batch continues and exits 1.

## Reading one row

* `commit`, `dirty`, `binaries`, `platform`, `cpus`, `options`, `trial` and
  model fields identify the run. Within one invocation, `sequence` is the
  one-based row number, including repeated size or depth entries. The
  `trial` counter restarts for each grid entry. Kernel identity includes its protocol,
  checkout manifest version and binary digest. Git must resolve to this
  checkout and its Git directory. A checkout commit alone
  cannot identify stale builds or local edits.
* Each trial runs a fresh Rust example. `prepare` parses the protocol DSL,
  using the protocol template embedded in the worker, emits and parses XRY,
  loads the independent semantics via TV JSON, and
  probes the kernel. Then `tv` runs translation validation, `bmc` runs the
  existing verifier including sanity, and `explore` runs explicit BFS.
  The stages run sequentially on the same model. The TV obligations include
  native timers in seconds and formula dimensions. `explore.states` counts
  states seen, which may be fewer than the total reachable states.
* `elapsed_ns` is stage wall time. Within TV and BMC, `sat_ns` sums CaDiCaL
  process wall times including proof production and `proof_ns` sums kernel
  DRAT check process wall times. The example forwards the real solver and
  kernel arguments and streams. It measures spawn through exit. Parent
  times include instrumentation, compilation, file I/O and validation.
  Child times overlap the parent and can overlap each other with parallel
  jobs. Never add them to the stage times or subtract them to infer CNF
  generation time. `cnf_bytes` and `drat_bytes` sum DIMACS and proof file
  sizes at invocation for completed calls only. Repeated inputs count
  repeatedly. Zero calls means no completed measurement of that kind.
* Compare `sat_attempts` and `proof_attempts` with `sat_calls` and
  `proof_calls` respectively. An attempt is recorded on entry to the
  proxy, before reading the input size or spawning the tool. A gap indicates
  attempts without a recorded completion, including interrupted work and
  launch errors. Both attempt counts are null when the stage has no attempt
  records, including runs with older workers. The extra logging contributes
  to parent wall time and is outside the child timers.
  Totals include failed calls and parallel work beyond the earliest violation.
  A stage records unexpected CaDiCaL exits (outside 10 and 20) and nonzero
  kernel exits in `tool_errors`. A negative `exit` identifies a signal
  terminating the tool, for example -15 for SIGTERM. The proxy reports
  128 plus the signal number to Forge. These failures make the measurement an `ERROR`
  even when a shallower witness already determined the BMC verdict.
* `stages.bmc.phase_errors` lists failed depth queries in reporting order.
  Each entry gives `failed_depth` and a `kind` of `solver`, `tool` or `rejected`.
  A normal solver exit can still lack a valid SAT model or a required proof.
  The benchmark uses `verify_spec_reporting_bmc_failures` to flag such rows
  as `ERROR` while retaining the verifier's earliest verdict. A phase and
  tool error can describe the same failure. These records exclude the
  initial sanity probe and depths never started.
* `wall_ns` includes worker launch and polling. `peak_tree_rss_bytes` is
  the maximum sampled sum of resident pages across the worker, proxies
  and descendants, excluding the Python driver. Sampling pauses about
  2 ms between scans. Short peaks and processes may be missed and shared
  pages may be counted repeatedly. `samples` counts usable samples.
* `LIMIT` preserves a BFS budget cutoff. `TIMEOUT` preserves a trial that
  exhausted the whole-worker wall budget in seconds. The process group is
  stopped. Only started stages appear. When a stage returns an error the
  worker records elapsed time up to that error. A stage interrupted before
  returning is `INCOMPLETE`
  with a null duration and partial counters. Missing or null measurements
  are unavailable. Neither cutoff establishes safety. Exit 0 allows these
  outcomes, so inspect every row. `MISMATCH` or `ERROR` makes the batch exit
  1 after all trials. A worker launch or trial I/O failure records an
  `ERROR` with a diagnostic and null measurements, then the sweep continues.
  A timeout during a later stage preserves any earlier
  mismatch or error as the row result, with `timeout=true`. Count timed-out
  trials using this flag. Invalid options or missing prerequisites exit 2.
  Each binary version or protocol probe has a separate 30-second setup
  deadline. Failed probes, unreadable checkout metadata and values of
  `--jobs` or `--max-states` outside the native positive `usize` range
  exit 2 before the first trial.

To exercise cutoffs, run with `--max-states 1` or `--timeout 0.000001`.
The latter is a diagnostic example, not a timing criterion.

## CI smoke

After building the release kernel, run
`cargo build --manifest-path xiryu-forge-rs/Cargo.toml --example stage_cost`
and `python3 -B benchmarks/check_stage_cost.py`. CI uses a debug worker for
small semantic and accounting checks with no performance thresholds.
Use release builds for measurements. For isolated replay of existing
CNF/DRAT pairs see [the kernel benchmark](../xiryu-kernel/BENCHMARK.md).
