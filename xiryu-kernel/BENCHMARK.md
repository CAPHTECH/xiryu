# Replaying RUP checks (#152)

Linux x86-64, Rust 1.99.1, CaDiCaL 2.1.3, release builds. From the repository root,
save a baseline kernel and capture the UNSAT cases before timing. The wrapper assumes
the native solver's `--no-binary CNF PROOF` invocation. Keep each input pair together.

```sh
work=$(mktemp -d)
export PAIRS="$work/pairs"
mkdir "$PAIRS"
git archive 9e3278c xiryu-kernel | tar -x -C "$work"
cargo build --release --manifest-path "$work/xiryu-kernel/Cargo.toml" --bin xiryu-kernel
cargo build --release --manifest-path xiryu-kernel/Cargo.toml
cargo build --release --manifest-path xiryu-forge-rs/Cargo.toml
cat >"$work/capture" <<'SH'
#!/bin/sh
cadical "$@"
rc=$?
if [ "$rc" = 20 ]; then
    name=$(mktemp "$PAIRS/$CASE.XXXXXX")
    cp "$2" "$name.cnf" && cp "$3" "$name.drat" || exit 1
fi
exit "$rc"
SH
chmod +x "$work/capture"
(
  export XIRYU_CADICAL="$work/capture" XIRYU_KERNEL="$work/xiryu-kernel/target/release/xiryu-kernel"
  cli=xiryu-forge-rs/target/release/xiryu
  for f in examples/poc_approval/approval.xry examples/poc_peterson/peterson_safety.xry \
           examples/poc_peterson/peterson_liveness.xry examples/self_verify/xiryu_arch.xry
  do
    CASE=$(basename "$f") "$cli" check "$f"
  done
  CASE=tv "$cli" check --domain examples/declarative/order_flow.toml examples/declarative/order_safe.dsl
)
python3 xiryu-kernel/bench.py "$PAIRS" "$work/xiryu-kernel/target/release/xiryu-kernel" \
    xiryu-kernel/target/release/xiryu-kernel
```

The script prints SHA-256 for both inputs and checks the verdict on every replay.
It measures five wall times including process startup and parsing, alternating
binary order, and one separate peak RSS sample via zsh (whole MiB, coarse for
small cases). No solver time is included. Run with an empty directory for just
the generated cases. The table reports medians. The middle binary was saved
locally before fixing the review findings, with watch-based acceptance,
linear watch-list repair and registration of unknown variables on deletion.
The commands above reproduce the first and last builds. To measure a third
binary pass its path between them.

| Input | 9e3278c ms | Before review fixes ms | Revised ms | Peak MiB, same order |
|---|---:|---:|---:|---:|
| Approval BMC 11/11 | 0.87 | 0.97 | 0.90 | 1 → 1 → 1 |
| Peterson induction 31/66 | 0.73 | 0.82 | 0.80 | 1 → 1 → 1 |
| Declarative check including TV 49/145 | 0.87 | 0.94 | 0.94 | 1 → 2 → 1 |
| Peterson complete LTL 4568/4807 | 514.04 | 59.74 | 61.58 | 3 → 2 → 3 |
| Peterson complete LTL 967/590 | 36.78 | 7.27 | 7.37 | 2 → 2 → 2 |
| Peterson complete LTL 906/536 | 27.92 | 5.32 | 6.07 | 2 → 2 → 2 |
| 6000 variables, forward | 1.26 | 2.01 | 2.43 | 2 → 3 → 3 |
| 6000 variables, reverse | 39.55 | 2.46 | 2.48 | 2 → 3 → 3 |
| long-5000 | 1.46 | 11.57 | 2.39 | 2 → 3 → 3 |
| long-10000 | 1.92 | 39.97 | 3.96 | 2 → 4 → 5 |
| long-20000 | 3.16 | 149.41 | 8.19 | 3 → 7 → 9 |
| units-10000 | 2.30 | 26.41 | 2.67 | 3 → 3 → 3 |
| units-20000 | 3.62 | 103.38 | 4.68 | 4 → 4 → 5 |
| units-40000 | 6.04 | 368.74 | 8.57 | 6 → 6 → 7 |
| absent-10000 | 1.55 | 1.89 | 1.42 | 2 → 2 → 1 |
| absent-1000000 | 78.93 | 133.15 | 65.69 | 73 → 66 → 1 |
| stream-10000 | 2.34 | 2.11 | 2.66 | 2 → 1 → 1 |
| stream-500000 | 101.75 | 102.16 | 126.94 | 69 → 1 → 1 |

All 25 solver pairs and 14 synthetic pairs verified. On the largest LTL case
(CNF SHA-256 `d7e1048e13c018f20826977da1306073aae3f1d101f011719603ded2f3967864`,
proof `244110626b05e6d9d908d9c3b4f9240cf534b5b3ec86ffd136c87a0968d1e6af`), the baseline range was 505.247–527.737 ms
and the revised range was 60.298–63.196 ms.
Timings depend on machine load. Small cases include substantial launch overhead.

* `long-N` advances along one N-literal clause. Circular replacement search
  avoids rescanning the entire false prefix at each propagation.
* `units-N` moves a unit into slot zero on every deletion. Repairing the
  watch list now uses a back pointer. Finding the clause by content still
  takes a linear search in the general case.
* `absent-N` deletes N distinct unknown variables before a binary addition.
  Lookups miss without expanding the variable table.
* `stream-N` alternates N additions and deletions with two fixed input units.
  The final empty clause is a separate step.

The revised kernel rechecks only selected active clauses before accepting a
step. This extra pass, clearing the reused assignment buffer and building
the watch index cost time on simple inputs. In particular the forward chain
already needs just one full sweep on the baseline. Running time and memory
are workload dependent. These measurements do not justify an arena or an
additional deletion index.
