# Organization Governance & Audit Evidence Pack (`examples/security/governance/`)

Combines Break-glass emergency privilege operations, CI/CD release governance,
policy-tampering prevention (`judgment --baseline`, `CODEOWNERS`), and solver-free
proof-bundle re-verification (`--proof-bundle` / `--recheck-bundle`) (Issue #405).

## Policy-Tampering Prevention Checklist

1. **Protect policy files via `CODEOWNERS` + Branch Protection** ([CODEOWNERS.example](CODEOWNERS.example)):
   prevent PR authors from relaxing `.dsl`, `.xry`, `xiryu-contract.toml`, `*.judgments.json`,
   `*allow*.toml`, `*waivers*.toml`, or `*trace_map*.toml` in the same PR.
2. **Audit judgment stores with `--baseline`**: catches silent deletion or downgrade to `undecided`
   (`TAMPERED`, exit `1`).
3. **Keep `guard --waivers` time-bounded and auditable**: expired waivers fail (`exit 1`), and
   `ERROR` / `SPEC ERROR` / `DOMAIN MISMATCH` / `VACUOUS` / `INCONCLUSIVE` / `REJECTED` can never
   be waived.
4. **Trust boundary for logs**: `trace check` verifies recorded logs only; pair with WORM audit
   sinks, mandatory egress/access proxies, and `trace attest` so unlogged bypasses cannot stay hidden.

## Commands (run from repository root)

```sh
XIRYU_BIN=./xiryu-forge-rs/target/release/xiryu
D=examples/security/governance

# 1. Break-glass emergency privilege operations
"$XIRYU_BIN" check --domain security_protocol "$D/break_glass_unsafe.dsl"                  # VIOLATION (exit 1)
"$XIRYU_BIN" check --domain security_protocol "$D/break_glass_safe.dsl"                    # VERIFIED (exit 0)
"$XIRYU_BIN" capability --domain security_protocol \
  --req "$D/break_glass_capabilities.txt" "$D/break_glass_safe.dsl"                        # SATISFIED (exit 0)
"$XIRYU_BIN" judgment --domain security_protocol \
  --store "$D/break_glass.judgments.json" "$D/break_glass_safe.dsl"                        # SATISFIED (exit 0)
"$XIRYU_BIN" judgment --domain security_protocol \
  --store "$D/break_glass_tampered.judgments.json" \
  --baseline "$D/break_glass.judgments.json" "$D/break_glass_safe.dsl"                     # TAMPERED (exit 1)
"$XIRYU_BIN" trace check --domain security_protocol --jsonl \
  --map "$D/break_glass_trace_map.toml" "$D/break_glass_safe.dsl" "$D/break_glass_audit_ok.jsonl"      # CONFORMS (exit 0)
"$XIRYU_BIN" trace check --domain security_protocol --jsonl \
  --map "$D/break_glass_trace_map.toml" "$D/break_glass_safe.dsl" "$D/break_glass_audit_tamper.jsonl"  # INVALID_TRACE (exit 5)

# 2. CI/CD release governance
"$XIRYU_BIN" check --domain security_protocol "$D/release_control_unsafe.dsl"              # VIOLATION (exit 1)
"$XIRYU_BIN" check --domain security_protocol "$D/release_control_safe.dsl"                # VERIFIED (exit 0)
"$XIRYU_BIN" capability --domain security_protocol \
  --req "$D/release_control_capabilities.txt" "$D/release_control_safe.dsl"                # SATISFIED (exit 0)

# 3. Unified PR contract gate (`xiryu-contract-report/v1` + `xiryu-contract-evidence/v1`)
tmp=$(mktemp -d)
"$XIRYU_BIN" contract check --json --evidence-out "$tmp/evidence.json" "$D/xiryu-contract.toml"  # PASS (exit 0)

# 4. Third-party audit proof bundle export + solver-free kernel-only recheck
"$XIRYU_BIN" check --proof-bundle "$tmp/bundle" "$D/break_glass_audit.xry"                 # VERIFIED (exit 0)
sha=$(python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$tmp/bundle/manifest.json")
PATH="" XIRYU_CADICAL=/nonexistent "$XIRYU_BIN" check \
  --recheck-bundle --manifest-sha256 "$sha" \
  --kernel ./xiryu-kernel/target/release/xiryu-kernel \
  --json --evidence "$tmp/bundle"                                                          # VERIFIED (exit 0, unsat_drat_kernel_rechecked)
rm -rf "$tmp"
```

## Scope / unmodeled (Honest Audit Boundary)

- **Not a legal compliance guarantee**: these checks do **not** certify SOC 2, ISO 27001, or PCI-DSS
  compliance by themselves.
- **Proof-bundle recheck boundary**: `--recheck-bundle` proves **only** that the saved CNF formulas
  under the pinned `manifest.json` SHA-256 are UNSAT according to `xiryu-kernel` (without CaDiCaL or
  AI). It does **not** prove spec-to-CNF translation soundness, producer authenticity, non-vacuity
  of `init`, spec-to-code equivalence, or absence of unlogged bypasses.
- Always retain the verbatim `Scope:` and `unmodeled:` lines in audit packets.
