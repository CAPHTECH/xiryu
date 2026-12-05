# xiryu (犀龍 / Rhino-Dragon)

**A hybrid formal verification framework where an Untrusted AI (Dragon) dynamically generates domain-specific specifications and proofs, while minimal, zero-dependency Trusted Kernels (Rhino) mechanically audit every result.**

[日本語 README](README.ja.md) | [Architecture](docs/architecture.en.md) | [DSL Reference](docs/dsl-reference.en.md) | [AI Agent Skill](skills/xiryu/SKILL.md)

---

## Concept & Name Origin

Named after **Sairyu (犀龍)**, the legendary Rhino-Dragon from the folklore of Azumino, Nagano, Japan:
* **Rhino (`xiryu-kernel` & `xiryu-tt`):** Minimal (a few hundred lines each: ~280 LOC for `xiryu-kernel`, ~380 LOC for `xiryu-tt`), zero-dependency Rust proof checkers forming the Trusted Computing Base (TCB). Small enough to be fully audited by humans and formally verified.
* **Dragon (`xiryu-forge`):** Untrusted AI-assisted frontend that translates natural language requirements into domain-specific formal languages (`.xry`) or dependent-type proof terms (`.xrytt`).

By separating synthesis from verification (the **de Bruijn criterion** applied to AI), `xiryu` extracts mathematical certainty from untrusted AI outputs.

---

## Supported Formal Methods (v0.3)

| Method | Kernel | Capabilities |
| :--- | :--- | :--- |
| **Static Constraint Verification** | `xiryu-kernel` (DRAT) | RBAC policies, feature-flag conflicts, business rule consistency |
| **Bounded Model Checking (BMC)** | `xiryu-kernel` (DRAT) | State-transition safety up to $K$ steps with counterexample traces |
| **k-Induction** | `xiryu-kernel` (DRAT) | **Infinite-step** safety proofs with `enum` and bounded `int` bit-blasting |
| **Linear Temporal Logic (LTL)** | `xiryu-kernel` (DRAT) | Liveness verification (`eventually`, `always_eventually`) via Lasso loop detection |
| **Meta-Verification** | `xiryu-forge/mutator.py` | Mutation testing of specs/rules to catch weak or vacuous checks |
| **Dependent-Type Theorem Proving** | `xiryu-tt` (Type Theory) | Deductive proofs with mathematical induction (`NatRec`) and equality (`EqRec`) |

---

## Quick Start

### Prerequisites
* Rust (`cargo`)
* Python 3.10+
* CaDiCaL SAT solver (`brew install cadical` on macOS, `sudo apt install cadical` on Debian/Ubuntu)
  * xiryu looks for the solver in the `XIRYU_CADICAL` environment variable first, then for `cadical` on `PATH`
    (e.g. `export XIRYU_CADICAL=/opt/cadical/bin/cadical`). If it is not found, xiryu prints a one-line error and exits with code 2.

### 1. Build the Trusted Kernels

```bash
cd xiryu-kernel
cargo build
cd ..
```

### 2. Run Verification Examples

```bash
# Static RBAC verification
python3 xiryu.py check examples/poc_rbac/policy.xry

# Workflow Bounded Model Checking (BMC)
python3 xiryu.py check examples/poc_approval/approval.xry

# Infinite-step safety proof (k-Induction)
python3 xiryu.py check examples/poc_retry/retry_limit.xry

# LTL Liveness & livelock detection (intentionally buggy spec: expect VIOLATION, exit code 1)
python3 xiryu.py check examples/poc_ltl/liveness_approval.xry

# Meta-verification (mutation testing)
python3 xiryu.py meta examples/poc_approval/approval.xry

# Dependent-type theorem proving (forall n, add n 0 = n)
python3 xiryu.py prove examples/poc_theorem/add_zero.xrytt

# Forge .xry from natural language requirements and verify
python3 xiryu.py forge examples/poc_approval/requirements.md -o out.xry --llm-cmd "claude -p"
```

### 3. Run the Tests

The test suite uses only the Python standard library (`unittest`). Build the kernels first, then run from the repository root:

```bash
python3 -m unittest discover -s tests -v
```

Tests that need CaDiCaL are skipped (with a message) if it cannot be found via `XIRYU_CADICAL` or `PATH`; tests that need the kernels are skipped if `cargo build` has not been run. `forge` tests use a fake local LLM script and never call a real LLM.

---

## Self-Verification & Chain of Trust

1. **Architecture Self-Check:** `python3 xiryu.py check examples/self_verify/xiryu_arch.xry`
2. **Rust Memory Safety & Bounded Soundness (Kani):** `cd xiryu-kernel && cargo kani`
3. **Full Mathematical Soundness Proof (Lean 4, zero `sorry`):** `lean xiryu-proof/XiryuSoundness.lean`

---

## Using xiryu from AI Agents

`skills/xiryu/` bundles a skill definition (`SKILL.md` plus references) for AI agents such as Claude Code. Place it at `.claude/skills/xiryu` and the agent can autonomously run formal verification of requirements and theorem proving.
