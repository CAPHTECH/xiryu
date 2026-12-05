---
name: xiryu
description: Formal verification and theorem proving with xiryu (犀龍). Use when checking requirements, RBAC/business rules or state-transition workflows (approval flows, retries, UI states) for safety violations (bmc / k-induction) or livelocks (ltl), when auditing a .xry spec for vacuity with mutation testing (meta), or when writing and machine-checking .xrytt dependent-type proofs (Nat induction, equality). Covers the CLI commands check/meta/prove/forge, the .xry and .xrytt syntax, and how to interpret VERIFIED / VIOLATION / REJECTED without overclaiming.
---

# xiryu (犀龍)

xiryu turns a small spec language (`.xry`) into SAT problems, solves them with CaDiCaL,
and has a small Rust kernel re-check every UNSAT proof (DRAT). `.xrytt` proof terms are
checked by a separate dependent-type kernel (`xiryu-tt`). Use it to find counterexamples
and to back claims with a checker result instead of your own reasoning.

## 0. Locate and prepare the install (do this first)

xiryu is not on PATH. It is a checkout containing `xiryu.py`, `xiryu-forge/` and `xiryu-kernel/`.
Set a shell variable to it (`XIRYU_HOME` is this skill's convention; xiryu itself reads no env var).
Ask the user for the path if `XIRYU_HOME` is not set and you cannot find the checkout.

```bash
XIRYU="${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}"   # the dir that contains xiryu.py
(cd "$XIRYU/xiryu-kernel" && cargo build)                      # builds target/debug/xiryu-kernel and xiryu-tt
command -v cadical                                             # .xry checks need CaDiCaL on PATH
python3 "$XIRYU/xiryu.py" check my_spec.xry                    # spec paths are relative to YOUR cwd
```

- The kernels are looked up only at `$XIRYU/xiryu-kernel/target/debug/` (a `--release` build is not used).
- If `cadical` is missing or the kernels are not built, you get a Python `FileNotFoundError`
  traceback (exit 1), not a verification result. See `references/troubleshooting.md`.

## 1. Commands

| Command | Purpose |
| :--- | :--- |
| `python3 "$XIRYU/xiryu.py" check <spec.xry>` | Verify a spec (mode from the file: bmc / induction / ltl) |
| `python3 "$XIRYU/xiryu.py" meta <spec.xry>` | Mutation test: delete each `rule`/`trans` line, expect VIOLATION |
| `python3 "$XIRYU/xiryu.py" prove <proof.xrytt>` | Type-check every `(def ...)` with `xiryu-tt` |
| `python3 "$XIRYU/xiryu.py" forge <requirements.md> [-o out.xry] [--llm-cmd "CMD"]` | Pipe a prompt + requirements to an LLM CLI (default `claude -p`), write its output as `.xry`, then `check` it |

There are no other flags. `forge` calls a real LLM by default; only run it if the user wants that,
and review the generated spec yourself — it is untrusted output (code-fence lines are stripped, nothing else).

## 2. Results and exit codes — read the status line, not just the exit code

| Command | Output line | Exit | Meaning |
| :--- | :--- | :--- | :--- |
| check | `[xiryu] Result: VERIFIED` + `Detail: VERIFIED (BMC)` / `INFINITE-STEP VERIFIED (k-Induction)` / `LIVENESS VERIFIED (LTL Lasso-Free)` | 0 | Kernel accepted the UNSAT proof of the generated CNF |
| check | `[xiryu] Result: VIOLATION` + `Counterexample Trace` | 1 | SAT model found (not kernel-checked) |
| check | `[xiryu] Result: REJECTED` + `Detail: REJECTED: ...` | 1 | Kernel refused the solver's proof: no conclusion either way |
| any | Python traceback (`ValueError: Undefined variable ...`, `Unsupported syntax`, `FileNotFoundError`) | 1 | Spec/setup error, **not** a violation |
| meta | `[meta] PASS (caught)` / `[meta] WARN (...)` / `[meta] FAIL: Base spec must be VERIFIED` | 0 only if every mutant was caught | WARN = removing that line still verifies |
| prove | `[xiryu-tt] Result: VERIFIED` + `QED [name]` lines + `VERIFIED (ALL THEOREMS QED)` | 0 | Every def type-checked |
| prove | `[xiryu-tt] Result: REJECTED` + `REJECTED [name]: ...` or `Parse error: ...` | 1 | First failing def; later defs were not checked |
| forge | as check | 0/1; 2 if the LLM command failed | |

Exit 1 is shared by VIOLATION, REJECTED and crashes. Always quote the status line.

## 3. Workflow for `.xry` (requirements, policies, workflows)

1. Write the spec (syntax and parser limits: `references/xry-dsl.md`). Pick the mode:
   - static rules → `mode bmc`, `steps 0`;
   - "can this go wrong within K steps" → `mode bmc`, `steps K` (bounded);
   - "never, for runs of any length" → `mode induction` (unbounded safety);
   - "eventually / no livelock" → `mode ltl` with `eventually` / `always_eventually`.
2. `check`. Interpret with `references/interpreting-results.md`. Key points:
   - **bmc VERIFIED is bounded**: no violation in paths of exactly `steps` transitions. Say "verified up to N steps".
   - **induction VIOLATION may be spurious**: if the trace has `steps+2` states (Step 0..N+1) and Step 0
     does not satisfy `init`, it is a counterexample-to-induction (CTI). Confirm with `mode bmc` at a larger
     `steps`; if unreachable, add a helper invariant **as an extra `forbid`** (it gets proved too), never as
     `rule` (a `rule` is an unproved assumption that can hide real bugs).
   - **ltl VERIFIED is bounded**: no lasso-shaped counterexample of length ≤ `steps`; there is no fairness.
3. Sanity-check before reporting VERIFIED (a VERIFIED spec can be vacuous):
   - reachability probe: temporarily add `forbid <state you expect to be reachable>` — it must give VIOLATION;
   - `meta` and explain every WARN.
4. Report: mode, `steps`, status line, trace (if any), what the spec assumes (`rule`/`init`), and what is not covered.

## 4. Workflow for `.xrytt` proofs

Write `(def name Type term)` forms (`references/xrytt-tt.md` has templates that pass), run `prove`,
fix the first `REJECTED [name]` and rerun. REJECTED means the proof term did not check — not that the
statement is false. Never reuse a def name as a binder name (see the soundness bug in that reference).

## 5. What VERIFIED does and does not mean (trust boundary)

- Trusted: the Rust kernels. `xiryu-kernel` only certifies "this CNF file is UNSAT".
- Untrusted: everything in Python — parsing `.xry`, the CNF encoding, the induction/lasso construction,
  the counterexample decoding — and your translation of the requirements into `.xry`.
- So VERIFIED = "the property holds **in the model you wrote**, within the mode's bound". It does not
  validate the model against the real system, and VIOLATION traces are not kernel-checked (replay them by hand).
- A spec with no `forbid` (bmc/induction), an unknown `mode`, or contradictory `rule`s also prints VERIFIED.

## Guardrails

- Never claim a property holds unless the run printed VERIFIED with exit 0, and state the mode and bound.
- Never weaken the property or add `rule`s just to make a check pass; if you add assumptions, report them.
- Distinguish "VIOLATION in the model" from "bug in the system": check the trace against the requirements.
