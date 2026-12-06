---
name: xiryu
description: Formal verification and theorem proving with xiryu (犀龍). Use when checking requirements, RBAC/business rules or state-transition workflows (approval flows, retries, UI states) for safety violations (bmc / k-induction) or livelocks (ltl), when auditing a .xry spec for vacuity with mutation testing (meta), or when writing and machine-checking .xrytt dependent-type proofs (Nat induction, equality). Covers the CLI commands check/meta/prove/forge, the .xry and .xrytt syntax, and how to interpret VERIFIED / VIOLATION / INCONCLUSIVE / VACUOUS / REJECTED / SPEC ERROR and the exit codes without overclaiming.
---

# xiryu (犀龍)

xiryu turns a small spec language (`.xry`) into SAT problems, solves them with CaDiCaL,
and has a small Rust kernel re-check every UNSAT proof (DRAT, RUP steps only). `.xrytt` proof terms are
checked by a separate dependent-type kernel (`xiryu-tt`). Use it to find counterexamples
and to back claims with a checker result instead of your own reasoning.

## 0. Locate and prepare the install (do this first)

xiryu is not on PATH. It is a checkout containing `xiryu.py`, `xiryu-forge/` and `xiryu-kernel/`.
`XIRYU_HOME` is this skill's convention (xiryu itself does not read it); ask the user for the path if it is not set.

```bash
# expect-exit: 0
# expect-stdout: [xiryu] Result: VERIFIED
XIRYU="${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}"   # the dir that contains xiryu.py
(cd "$XIRYU/xiryu-kernel" && cargo build -q)                   # builds target/debug/xiryu-kernel and xiryu-tt
[ -n "${XIRYU_CADICAL:-}" ] || command -v cadical              # CaDiCaL: $XIRYU_CADICAL, else `cadical` on PATH
python3 "$XIRYU/xiryu.py" check "$XIRYU/examples/poc_approval/approval.xry"   # spec paths are relative to YOUR cwd
```

Only `$XIRYU/xiryu-kernel/target/debug/` is used (a `--release` build is not). Missing tools give one line
`[xiryu] ERROR: ...` and exit 2 — see `references/troubleshooting.md`.

## 1. Commands

| Command | Purpose |
| :--- | :--- |
| `python3 "$XIRYU/xiryu.py" check [--auto-steps [MAX]] [--domain NAME] [--emit-xry PATH] [-v\|--verbose] [--no-cache] [--reference-timeout S] [--reference-memory MiB] [--require-reference] <spec> [more ...]` | Verify specs (`.xry` directly, or a domain spec when `--domain NAME` runs the acceptance gate live, then checks each spec with both the translator pipeline and the independent `reference.py`, and proves the `.xry` 1-step equivalent to the reference's own semantics; gate failure or `DOMAIN MISMATCH` exits 2; reference over budget gives only a labelled 2-implementation verdict, and only if that translation validation passed and the spec is within the gate's size envelope (else `INCONCLUSIVE` exit 3, or exit 2 without a passing translation validation); `--require-reference` refuses 2-implementation verdicts). `--auto-steps` applies only to `induction` / `ltl_complete` (exit 2 on `mode bmc` domains) |
| `python3 "$XIRYU/xiryu.py" domain list / check / verify / new` | List, gate-test (`domain check <name>` with fixed + fresh seeds), live-gate-verify (`domain verify`), or LLM-synthesize + immediately gate-check (`domain new`, runs generated Python locally) domain DSLs under `domains/` — see `references/domain-dsl.md` |
| `python3 "$XIRYU/xiryu.py" meta [--depth N] <spec.xry>` | Mutation test: delete each `rule`/`trans`/fairness line and set each `action` guard to `true`, expect VIOLATION. `--depth N`: an induction mutant that is INCONCLUSIVE is re-checked by BMC up to depth N |
| `python3 "$XIRYU/xiryu.py" prove <proof.xrytt>` | Type-check every `(def ...)` with `xiryu-tt` |
| `python3 "$XIRYU/xiryu.py" forge <requirements.md> [-o out.xry] [--llm-cmd "CMD"]` | Pipe a prompt + requirements to an LLM CLI (default `claude -p`), write its output as `.xry`, then `check` it |

There are no other flags. `forge` calls a real LLM by default; only run it if the user wants that,
and review the generated spec yourself — it is untrusted output.

## 2. Results and exit codes — quote the status line, not just the exit code

With several specs in one `check` (plain or `--domain`), each spec's result or error goes under `=== <path> ===` on stdout (also `SPEC ERROR` / `ERROR`, which go to stderr for a single spec), followed by one `[xiryu] Summary: exit <code> <STATUS>: <path>` line per spec. The exit code is the maximum over specs, so a `SPEC ERROR` (2) can hide behind a `VACUOUS`/`INCONCLUSIVE` (3): read the Summary lines, not just the exit code. `-v`/`--verbose` and `--no-cache` are domain-only (see `references/domain-dsl.md`).

| Command | Status | Exit | Meaning |
| :--- | :--- | :---: | :--- |
| check / forge | `VERIFIED` | 0 | Kernel accepted every UNSAT proof. Scope is in `Detail:`: `VERIFIED UP TO N STEPS (BMC)`, `INFINITE-STEP VERIFIED (k-Induction)`, `NO LASSO WITHIN N STEPS (bounded LTL)`, `INFINITE-STEP VERIFIED (complete LTL, steps=N)` |
| | `VIOLATION` | 1 | Counterexample trace from `init` (solver model checked against every CNF clause, not kernel-checked); ltl traces have exactly N transitions, not necessarily the shortest lasso |
| | `SPEC ERROR` (stderr) | 2 | Invalid `.xry` (`SPEC ERROR: <file>:<line>: ...`); nothing verified (`forge`: `[forge] Generated .xry is invalid: ...`) |
| | `ERROR` (stderr) | 2 | Missing cadical/kernel, unreadable file, solver/kernel failure (bad exit, invalid SAT model, killed); forge: unreadable requirements, unwritable `-o`, empty `--llm-cmd`, LLM command not found/failed |
| | `INCONCLUSIVE` | 3 | induction: nothing bad within `steps`, but the inductive step failed; trace = CTI. ltl_complete: no fair lasso within `steps`, but completeness not reached; raise `steps` |
| | `VACUOUS` | 3 | `init` + `rule`s contradictory, or (ltl modes) no fair infinite run within `steps` (kernel-certified): VERIFIED would be meaningless |
| | `REJECTED` | 4 | Kernel refused the solver's proof: no conclusion either way |
| check --domain / domain verify | `ERROR: DOMAIN MISMATCH: translator pipeline=A, reference=B` or `ERROR: DOMAIN MISMATCH: 1-step translation validation failed ...` (stderr) | 2 | The translator pipeline and the independent `reference.py` disagree on this spec (verdict, or the lowered transition system itself, with a domain-level witness): no verdict (domain DSL bug) |
| | `VERIFIED` / `VIOLATION` + `[xiryu] Assurance: <level> (...)` | 0 / 1 | Quote the Assurance line: `translator+semantics+evaluate` (normal), `translator+evaluate` (no translation validation), `translator+semantics` = **weaker**: reference over budget, Result line reads `VERIFIED (2-implementation agreement; explicit reference skipped)`; a mistake shared by translator and `semantics()` is not caught |
| | `INCONCLUSIVE` + `[xiryu] Assurance: none` | 3 | Reference over budget, translation validation passed, but the spec is larger than the gate's size envelope or `--require-reference` was given: not a verdict |
| | `ERROR: ... no verdict ... could not confirm within its budget` | 2 | Reference exceeded `--reference-timeout` (60 s) / `--reference-memory` (2048 MiB) and translation validation did not pass: not verified |
| meta | `[meta] PASS` / `WARN` / `UNDECIDED` / `FAIL` | 0 / 1 / 2 | 0 only if base VERIFIED, at least one mutant, and every mutant VIOLATION; 2 on SPEC ERROR / ERROR |
| prove | `VERIFIED` + `QED [name]` lines | 0 | Every def type-checked |
| prove | `REJECTED` + `REJECTED [name]: ...` / `Parse error` | 1 | First failing def; later defs were not checked |
| prove | `ERROR` (stderr) | 2 | Missing `xiryu-tt` or unreadable file |

## 3. Workflow for `.xry` (requirements, policies, workflows)

1. Write the spec (syntax: `references/xry-dsl.md`). Pick the mode:
   static rules → `mode bmc`, `steps 0`; "can this go wrong within K steps" → `mode bmc`, `steps K`;
   "never, at any depth" → `mode induction`; "eventually / no livelock" → `mode ltl` (bounded) or
   `mode ltl_complete` (unbounded once `steps` is large enough). Prefer `action name: guard => effect`
   over raw `trans` for state machines: unmentioned variables keep their value automatically, but there is
   no implicit stutter (add `action idle: true => true` if "nothing happens" is allowed). `int` supports
   `+`/`-` and `< <= > >=` (`next.c == c + 1`; out-of-range results make the step impossible, no wrap-around).
   Split large specs with `include <relative path>` (shared model + one property file each). Add
   `weak_fair`/`strong_fair`/`fair` only for fairness the real system guarantees, and report them as assumptions.
2. `check`, then interpret with `references/interpreting-results.md`:
   - bmc VERIFIED = "no forbidden state within N steps" (every depth 0..N is checked). Say "up to N steps".
   - induction INCONCLUSIVE = no proof and no real counterexample. Add a helper invariant **as an extra
     `forbid`** (it gets proved too) that excludes the CTI's Step 0, or raise `steps`; never as `rule`.
   - ltl VERIFIED = no fair lasso counterexample within N steps; not a full liveness proof.
   - ltl_complete VERIFIED = no fair counterexample at any length, under the fairness lines. INCONCLUSIVE:
     raise `steps`. VACUOUS: no fair run exists within `steps` (fairness unsatisfiable, deadlock, or `steps` too small).
   - `weak_fair A`/`strong_fair A` treat "A's guard holds" as "A is enabled": make each fair action's guard
     imply its effect is possible, or VERIFIED can rest on runs being wrongly excluded.
3. Sanity-check before reporting VERIFIED: contradictory `init`/`rule` are caught as VACUOUS, but a target
   made unreachable by over-strong `trans`/`rule` is not. Run a reachability probe (temporarily
   `forbid <state you expect to be reachable>` → must give VIOLATION) and `meta`; explain every WARN/UNDECIDED.
4. Report: mode, `steps`, status + Detail line, trace (if any), what the spec assumes (`rule`/`init`), what is not covered.

## 4. Workflow for `.xrytt` proofs

Write `(def name Type term)` forms (`references/xrytt-tt.md` has templates that pass), run `prove`,
fix the first `REJECTED [name]` and rerun. REJECTED means the proof term did not check — not that the
statement is false. A file with no defs is VERIFIED vacuously, so check the expected `QED [name]` lines.

## 5. What VERIFIED does and does not mean (trust boundary)

- Trusted: the Rust kernels. `xiryu-kernel` only certifies "this CNF is UNSAT"; the runner pipes it the
  compiled CNF bytes on stdin (the solver's files are never reopened as the formula). The DRAT proof is
  a file written by the solver and is untrusted (a bad one is REJECTED). Not defended: a same-user
  process tampering with the kernel binary or the Python runner itself.
  Neither kernel is formally verified as a whole: `xiryu-tt` is covered by tests only, and the
  DRAT kernel has unit/CLI tests, small-bound Kani harnesses for its RUP check, and a Lean proof about
  a model of its algorithm (parsers not modelled; model-to-code link informal).
- Untrusted: everything in Python — parsing `.xry`, the CNF encoding, the induction/lasso construction,
  the counterexample decoding — and your translation of the requirements into `.xry`.
- So VERIFIED = "the property holds **in the model you wrote**, within the Detail's bound". It does not
  validate the model against the real system, and VIOLATION traces are not kernel-checked (replay them by hand).
- Domain DSLs (`check --domain`): a verdict additionally means that, on this exact input, the translator's
  `.xry` was proved 1-step equivalent (kernel-certified) to the semantics the independently written
  `reference.py` builds with its own parser (Detail: `1-step translation validated (DRAT-certified; ...)`),
  and/or the reference's explicit search agreed (Detail: `cross-checked by independent reference: ...`; for
  VIOLATION also on the shallowest step). Say which one the Detail shows. Quote the domain-level
  counterexample; a `.xry` trace labelled NOT independently confirmed is the translator's word only. The
  translator and the reference can still share a misreading of the domain's `spec.md`. A
  `TV not applicable` translation is refused (`DOMAIN MISMATCH`) for domains whose `domain.json` says
  translation validation is `required` (the shipped `approval_flow`).

## Guardrails

- Never claim a property holds unless the run printed VERIFIED with exit 0; state the mode and the Detail line.
- INCONCLUSIVE, VACUOUS, REJECTED and SPEC ERROR are not "verified" and not "bug found". Say which one you got.
- Never weaken the property or add `rule`s just to make a check pass; if you add assumptions, report them.
- Distinguish "VIOLATION in the model" from "bug in the system": check the trace against the requirements.
