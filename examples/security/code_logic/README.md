# Code-Level Logical Security Verification (`examples/security/code_logic/`)

Connects formal security models to real executable code, concurrency races, structured audit logs,
source-execution attestation, and contract/drift gates (Issue #398).

## Operational Principles

1. **Write specs from requirements and threat models BEFORE reading implementation code.** Asking an
   AI to transcribe existing code into a DSFL model risks encoding implementation bugs as expected
   behavior—or inventing guards that the code does not actually enforce.
2. **Keep independent code review even when conformance and contract checks pass.** Model-driven
   testing covers only the declared actions, observations, and driven schedules.
3. **Separate tool responsibilities:**

| Tool / Approach | What It Catches Best |
| :--- | :--- |
| SAST (CodeQL / Semgrep) | Taint flows (SQLi, XSS, command injection), dangerous API sinks, hardcoded secrets |
| Fuzzing / DAST | Crashers, parser bugs, unexpected HTTP inputs, memory corruption |
| Language type safety / borrow checker | Memory safety, null safety, ownership, single-function invariants |
| **xiryu (`check` + `conformance` + `trace check` + `trace attest` + `contract check`)** | Multi-step authorization/BOLA logic bugs, parallel TOCTOU races, audit-log bypasses, mock-trap unexecuted guards, spec/policy drift |

## Files

| File | Purpose |
| :--- | :--- |
| `bola.dsl` | `security_protocol` BOLA/IDOR boundary model (`forbid_boundary_bypass`) |
| `bola_obs.toml`, `bola_plan.json`, `bola_impl.py` | Serial `xiryu-stdio/v1` conformance driver (`correct` vs `bola_bug`) |
| `bola_trace_map.toml`, `bola_audit_{ok,bypass}.jsonl` | Structured audit logs for `trace check --map --require-action` |
| `bola_capabilities.txt`, `xiryu-contract.toml` | PR contract gate bundle (`check` + `capability` + `structure` + `trace_check`) |
| `coupon_toctou.xry`, `coupon_obs.toml`, `coupon_impl.py` | Parallel `xiryu-stdio/v1` single-use coupon TOCTOU driver (`correct` vs `toctou_racy`) |
| `bola_attest.xry`, `bola_attest_trace.json`, `bola_{real,mock}.lcov` | `trace attest` (`#: src:` × LCOV) mock-trap detection |

## Commands (run from repository root)

```sh
XIRYU_BIN=./xiryu-forge-rs/target/release/xiryu

# 1. Verify formal models
"$XIRYU_BIN" check --domain security_protocol examples/security/code_logic/bola.dsl        # VERIFIED (exit 0)
"$XIRYU_BIN" check examples/security/code_logic/coupon_toctou.xry                           # VERIFIED (exit 0)

# 2. Serial conformance (BOLA/IDOR)
"$XIRYU_BIN" conformance --domain security_protocol \
  examples/security/code_logic/bola.dsl \
  examples/security/code_logic/bola_obs.toml \
  --plan examples/security/code_logic/bola_plan.json \
  --cmd "python3 examples/security/code_logic/bola_impl.py correct" \
  --check-properties                                                                        # exit 0

"$XIRYU_BIN" conformance --domain security_protocol \
  examples/security/code_logic/bola.dsl \
  examples/security/code_logic/bola_obs.toml \
  --plan examples/security/code_logic/bola_plan.json \
  --cmd "python3 examples/security/code_logic/bola_impl.py bola_bug" \
  --check-properties                                                                        # exit 1 (GUARD_FALSE)

# 3. Parallel conformance (single-use coupon TOCTOU double redemption)
"$XIRYU_BIN" conformance \
  examples/security/code_logic/coupon_toctou.xry \
  examples/security/code_logic/coupon_obs.toml \
  --cmd "python3 examples/security/code_logic/coupon_impl.py correct" \
  --parallel-rate 1.0 --episodes 4 --depth 3                                                # exit 0

"$XIRYU_BIN" conformance \
  examples/security/code_logic/coupon_toctou.xry \
  examples/security/code_logic/coupon_obs.toml \
  --cmd "python3 examples/security/code_logic/coupon_impl.py toctou_racy" \
  --parallel-rate 1.0 --episodes 4 --depth 3                                                # exit 1 (NON_LINEARIZABLE)

# 4. Structured audit-log verification (`trace check --map --require-action`)
"$XIRYU_BIN" trace check --domain security_protocol --jsonl \
  --map examples/security/code_logic/bola_trace_map.toml \
  --require-action read_order_a \
  examples/security/code_logic/bola.dsl \
  examples/security/code_logic/bola_audit_ok.jsonl                                          # CONFORMS (exit 0)

"$XIRYU_BIN" trace check --domain security_protocol --jsonl \
  --map examples/security/code_logic/bola_trace_map.toml \
  --require-action read_order_a \
  examples/security/code_logic/bola.dsl \
  examples/security/code_logic/bola_audit_bypass.jsonl                                      # INVALID_TRACE (exit 5)

# 5. Source execution attestation (`#: src:` x LCOV — catches mock/fake bypass)
"$XIRYU_BIN" trace attest \
  --lcov examples/security/code_logic/bola_real.lcov \
  --src-root examples/security/code_logic \
  examples/security/code_logic/bola_attest.xry \
  examples/security/code_logic/bola_obs.toml \
  examples/security/code_logic/bola_attest_trace.json                                       # ATTESTED (exit 0)

"$XIRYU_BIN" trace attest \
  --lcov examples/security/code_logic/bola_mock.lcov \
  --src-root examples/security/code_logic \
  examples/security/code_logic/bola_attest.xry \
  examples/security/code_logic/bola_obs.toml \
  examples/security/code_logic/bola_attest_trace.json                                       # UNATTESTED_SOURCE_EXECUTION (exit 4)

# 6. PR contract gate (`check` + `capability` + `structure` + `trace_check` + `code_refs`)
"$XIRYU_BIN" contract check --json examples/security/code_logic/xiryu-contract.toml         # PASS (exit 0)
```

## Detecting Code-Only Guard Removal (`contract check` + loose `codegraphen` bridge)

- `contract check` and `check --evidence` emit author-declared `code_refs` inside `xiryu-evidence/v1`.
- If a PR deletes an authorization check in `bola_impl.py` without changing `bola.dsl` or the sample
  audit log, `check` alone still passes—pair `code_refs` with optional `codegraphen` diff-impact
  analysis (no mandatory dependency) to flag touched implementation symbols for mandatory re-testing
  and human review.

## Scope / unmodeled

- `conformance` covers only the driven actions, plans, and concurrency schedules produced by the
  driver; it is not an unbounded proof over all OS thread interleavings.
- `trace check` verifies only logged executions (unlogged bypasses require WORM audit sinks and
  `trace attest` / integration tests).
- `trace attest` checks that LCOV recorded execution of the anchored function/line during the trace,
  not that every branch inside the function is bug-free.
- SAST/taint vulnerabilities (SQLi, XSS), memory safety, and cryptographic implementation bugs are
  unmodeled.
