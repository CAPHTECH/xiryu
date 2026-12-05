---
name: xiryu
description: Formal verification and theorem proving workflow using xiryu (犀龍). Use when verifying requirements specifications, RBAC policies, state-transition workflows (BMC / k-Induction), LTL liveness properties, or checking dependent-type mathematical proofs via minimal trusted Rust kernels.
---

# xiryu (犀龍) Agent Skill

Use `xiryu` to formally verify specifications, detect design/requirement flaws via counterexample traces, and mechanically check theorem proofs without trusting LLM reasoning alone.

## When to Use This Skill
- Verifying natural-language requirements or design specs for contradictions, privilege escalation, or missing edge cases.
- Checking state-transition workflows (approval flows, payment retries, UI states) for safety (`bmc` / `induction`) or liveness/livelock (`ltl`).
- Auditing formal specifications with mutation testing (`meta`) to ensure rules are not vacuous.
- Writing and mechanically verifying inductive mathematical proofs (`.xrytt`) with `xiryu-tt`.

## Prerequisites Check
Before running commands, ensure the trusted Rust kernels are built:
```bash
(cd xiryu-kernel && cargo build)
```
Ensure `cadical` is available in `PATH` for `.xry` checks.

## Core Workflows

### 1. Requirements & Design Verification (`.xry`)
1. Translate the user's requirements into a `.xry` file (see `references/xry-dsl.md`).
   - Choose `mode bmc` for static rules (`steps 0`) or finite-step workflows.
   - Choose `mode induction` for infinite-step safety proofs (add helper invariants via `rule` if the inductive step fails).
   - Choose `mode ltl` for liveness properties (`eventually`, `always_eventually`) to detect infinite loops/livelocks.
2. Run verification:
   ```bash
   python3 xiryu.py check <spec.xry>
   ```
3. Interpret the result:
   - `VERIFIED`: Mathematically audited by `xiryu-kernel` (DRAT). Proceed to step 4.
   - `VIOLATION`: Inspect the printed `Counterexample Trace` (and `[LOOP START]` for LTL). Report the exact failing transition sequence to the user and propose a specification fix.
   - `REJECTED`: Kernel rejected the solver's proof. Do not trust the result; inspect the CNF/proof.
4. Run meta-verification to confirm the specification is not vacuous:
   ```bash
   python3 xiryu.py meta <spec.xry>
   ```
   Report any `WARN` (redundant rule) to the user.

### 2. Dependent-Type Theorem Proving (`.xrytt`)
1. Write definitions and proof terms in S-expression syntax (see `references/xrytt-tt.md`).
2. Check the proof via the minimal dependent-type kernel:
   ```bash
   python3 xiryu.py prove <proof.xrytt>
   ```
3. If `REJECTED`, read the `Type mismatch` error, refine the proof term (e.g., motive `P` in `NatRec` or `EqRec`), and re-run until `VERIFIED (ALL THEOREMS QED)`.

## Guardrails
- **Never claim a property is verified** unless `xiryu-kernel` or `xiryu-tt` exited with code `0` (`VERIFIED`).
- Always run `meta` after achieving `VERIFIED` on a new `.xry` spec to rule out vacuous truth.
