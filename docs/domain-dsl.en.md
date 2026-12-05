# Domain-Specific Formal Languages (Domain DSLs) in `xiryu`

`xiryu` supports project-specific, domain-tailored verification languages under `domains/<name>/`.
Instead of lowering domain syntax directly to SAT/CNF (which would expand the trusted/encoder
testing burden from scratch), each domain DSL lowers to `.xry` as its intermediate representation (IR)
and then reuses the verified `.xry -> bmc_compiler -> CaDiCaL -> xiryu-kernel` pipeline.

`xiryu-kernel`, `xiryu-tt`, and the core `.xry` compiler are untouched.

---

## 1. Domain Package Layout (`domains/<name>/`)

Each domain package lives under `domains/<name>/` and contains six required artifacts plus `.gate.json`:

| File | Role | Trust / Independence Rule |
| :--- | :--- | :--- |
| `spec.md` | Human- and AI-readable syntax & semantics reference | Documents all constructs and guarantee limits |
| `translator.py` | Untrusted compiler: `translate(text: str) -> str` producing `.xry` | Must not import `reference`, `faults`, or `generator` |
| `reference.py` | Independent explicit-state oracle: `evaluate(text: str) -> dict` | AST-checked not to import `translator`, `bmc_compiler`, `runner`, `mutator`, `forge`, `importlib`, or `exec`/`eval` |
| `generator.py` | Deterministic program generator: `generate(seed: int, index: int)` | Must produce diverse cases hitting both `VERIFIED` and `VIOLATION` |
| `faults.py` | Fault-injection patterns `FAULTS: dict[str, tuple[str, list[tuple[str, str]]]]` | At least 3 faults; each `(old, new)` pattern must match `translator.py` exactly once |
| `examples/manifest.json` + examples | Shipped examples with `"expected"` verdicts | Must cover every file in `examples/` and include both `VERIFIED` and `VIOLATION` |
| `.gate.json` | Content-hashed gate receipt written only on pass | Covers SHA-256 of all files above; any modification marks the domain `STALE` |

---

## 2. CLI Commands

```bash
# List domains and gate status (ACCEPTED / UNVERIFIED / STALE / MISSING)
python3 xiryu.py domain list

# Run the acceptance gate (examples + N generated differential checks + fault injection)
python3 xiryu.py domain check approval_flow
python3 xiryu.py domain check approval_flow --count 200 --seed 2026

# Verify a domain spec (refuses with exit 2 unless gate status is ACCEPTED)
python3 xiryu.py domain verify approval_flow domains/approval_flow/examples/safe_workflow.aflow
python3 xiryu.py check --domain approval_flow domains/approval_flow/examples/safe_workflow.aflow --emit-xry /tmp/out.xry

# AI-synthesize a new domain package under domains/<name>/ and immediately gate-check it
python3 xiryu.py domain new <name> <requirements.md> --llm-cmd "claude -p"
```

### Exit Codes
- `domain check`: `0` gate passed & `.gate.json` written, `1` gate failed (receipt removed), `2` missing CaDiCaL/kernel or bad arguments.
- `domain new`: `0` generated & gate passed, `1` generated but gate failed (domain remains unverified), `2` LLM/bundle error or bad arguments.
- `domain verify` / `check --domain`: `0`/`1`/`3`/`4` same as `check`, or `2` (`ERROR`) if the domain is `UNVERIFIED`, `STALE`, or `MISSING` (never exits `0` on an unaccepted domain).

---

## 3. Guarantee Scope (Important)

Passing `xiryu.py domain check <name>` is **NOT** a mathematical proof that `translator.py` is bug-free for all possible inputs.

What a `PASSED` gate certifies is empirical within bounded evidence:
1. All shipped examples in `examples/manifest.json` gave the expected verdict in both `reference.py` and `translator.py -> .xry -> CaDiCaL -> xiryu-kernel`.
2. Across all `count` deterministic programs from `generator.py` (`>= 50`, default `200`), there were **zero** verdict discrepancies between `reference.py` and the `.xry` pipeline (including both `VERIFIED` and `VIOLATION` coverage).
3. Every injected bug in `faults.py` (`>= 3`) caused at least one detectable discrepancy (`mismatches > 0`), calibrating that the generator + oracle suite is sensitive to translation defects.
4. Once lowered to `.xry`, UNSAT certificates are still mechanically verified by `xiryu-kernel` (and the `.xry -> CNF` compiler remains calibrated by `tests/differential/`).
