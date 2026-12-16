# Lean model vs `xiryu-kernel` (Rust): gap analysis

Scope: `xiryu-proof/XiryuSoundness.lean` (Lean) against `xiryu-kernel/src/main.rs` (Rust, 276 lines, at
commit `6d4c9d7`). Labels: **[R]** = my inference (with the condition under which it would be wrong);
**[U]** = not verified. Everything else was observed (command + exit code given).

## Watched clause selection and streamed proof input (#152)

Earlier versions below use a full database sweep. The current Rust checker
uses two watched positions to propose a sequence of clause IDs. It looks up
each ID in the current database and reruns `is_rup` on those clauses with a
cleared assignment. The proposal supplies no literal values to this check.
Only the replay can accept a step. Even a mistaken choice of active clauses
must pass the same check. Missing reasons can cause a rejection.

* **Lean.** `watchedRup_sound` lifts the result of `rupCheck` on any sequence
  of active clauses to `IsRUP` on the full database by induction on
  `DerivesContra`. The sequence may contain repetitions. This does not
  require an assumption that the scheduler found every replacement. The
  reference executable `verifyImpl` still runs on the full database.
* **Rust.** Each watch records both the position in the original clause and
  the slot in the watch list. On removal the displaced entry's slot is
  repaired, then any moved clause's IDs are updated. Unit clauses use list
  zero. Searching for a new watch resumes after the old position and wraps
  once. The two positions can have equal literal values. An early conflict
  leaves unvisited entries in place. Clause order within a literal list
  has no role in the acceptance test.
* **Bounds.** Kani calls the production `is_rup` on slices, including two
  consecutive checks sharing assignment storage. Fixed-size input arrays
  with symbolic prefix lengths represent every clause within the original
  bounds. The arbitrary-literal harness still admits zero and `i32::MIN`.
  These harnesses exclude watch selection, dense numbering, the parser,
  and the add/delete loop. The correspondence between Rust and Lean is
  informal. Neither proof establishes completeness or termination.
* **Tests.** The unit tests in `src/main.rs` compare the active database and
  the results of selection plus replay with a full sweep over 80,000 seeded
  operations. Separate truth-table tests check accepted RUP steps and the
  end-to-end rejection of proofs for satisfiable inputs.
* **Input compatibility.** A DIMACS header following literals can lower the
  variable bound below an already parsed variable. Only then do we retain
  parsed proof steps and use the proof-wide maximum and original scan order.
  In the usual case memory depends on CNF text, variables introduced by
  the CNF or additions, active clauses, retained capacities and the longest
  line. A deletion cannot register new variables. After a verdict the
  checker still scans the rest of the proof for syntax and read errors.

See [benchmark and reproduction commands](../xiryu-kernel/BENCHMARK.md).
With Kani 0.68.0 and CBMC 6.11.0, all four RUP harnesses passed sequentially
and the non-vacuity cover was reached (1/1). To reproduce from the repo root,
run `(cd xiryu-kernel && ulimit -v 25000000 && cargo kani --bin xiryu-kernel --output-format terse)`
on Linux. This result covers the replay function at the bounds above.

## Status update: Rust kernel at merge commit `cf689c7`

The Rust kernel was changed after this analysis. Line numbers in §2–§4 still refer to `6d4c9d7`.

| Item | Status at `cf689c7` | Evidence |
|---|---|---|
| R1 (header clause count not checked; stray `0` line) | **fixed in Rust** | `parse_cnf` rejects a clause count that differs from the header. `sat_trailing0.cnf` (§4) + empty proof → `CNF Parse Error: Clause count mismatch: header says 1, found 2`, exit 2 |
| Last clause without terminating `0` (row 5) | **fixed in Rust** | `p cnf 2 1` / `1 2` → `CNF Parse Error: Last clause is not terminated by 0`, exit 2 |
| `i32::MIN` (row 1, §4 robustness) | **fixed in Rust** | new `parse_lit` rejects `-2147483648` in CNF and DRAT. `-2147483648 0` as a proof → `DRAT Parse Error: Invalid proof token: -2147483648`, exit 2 (debug binary; no panic) |
| R2 (`assign_lit` conflates out-of-range and conflict, row 7g) | **fixed in Rust** | `assign_lit` returns `Ok` / `Conflict` / `OutOfRange`; `OutOfRange` → `return false` (reject) at both call sites |
| `verify`, `main` | unchanged | function bodies are textually identical at `6d4c9d7` and `cf689c7` (compared by script) |
| Non-canonical tokens / header (round-2 review N1; later than `cf689c7`) | **fixed in Rust** | `parse_lit` accepts only `0` or `-?[1-9][0-9]*`; the header must be exactly `p cnf <nvars> <nclauses>` with canonical counts. A proof consisting of `-0` for `p cnf 1 2` / `1 0` / `-1 0` → `DRAT Parse Error: Invalid proof token: -0`, exit 2 (was `VERIFIED`). `main` additionally reads the CNF from stdin when its first argument is `-`; `verify` and `is_rup` are unchanged |

What this means for the Lean model:

* The parser changes (`parse_lit`, `parse_cnf`, `parse_drat`) do not affect the Lean proof: the Lean model does
  not model parsing (rows 5–6 stay "not modeled"). The fixes make the Rust parsers stricter; they are covered by
  tests (`cargo test`), not by Lean or Kani.
* `is_rup`: the only change is that `OutOfRange` now returns `false` instead of `true`. [R] This is
  behaviour-preserving for every input, not only reachable ones: at both call sites the literal is range-checked
  (`return false`) just before `assign_lit` is called, so `OutOfRange` cannot occur. The rust-kernel team also
  reports it as behaviour-preserving on reachable inputs. Wrong if a path reaches `assign_lit` without that check.
  The Lean `rupCheck` has no range checks (row 7f), so row 7g no longer describes a latent hazard in Rust.
* Differential test (§3) re-run on the `cf689c7` release binary, same script, seed 7, 1500 cases: Rust accepted 699
  and rejected 801 (the same verdicts as at `6d4c9d7`; the generated cases were identical), Lean `verifyImpl 100`
  gave the same verdict in **1500/1500** cases, and 0 accepted formulas were satisfiable. The comparison still
  reports 16 mismatches against the "deletion is a no-op" model mutant, so it can detect divergence.
* `cd xiryu-proof && lean XiryuSoundness.lean` → exit 0 (Lean 4.36.0). The Lean file was not changed.
* Kani (§5.4): the rust-kernel team reports `cargo kani` → 3 harnesses SUCCESSFUL (Kani 0.68.0 / CBMC 6.11.0).
  They cover `is_rup` only, at 3 variables; `verify()` and the parsers are not covered. Not re-run here [U].

## Status update: strict DRAT grammar, `is_rup` target validation (parent `cba0a97`)

Review findings #5 and #14. Line numbers in §2–§4 still refer to `6d4c9d7`; row 6 below is superseded.

| Item | Change | Evidence |
|---|---|---|
| `parse_drat` (row 6) | **stricter.** One grammar: every non-empty, non-comment line is `[d] lit* 0`, i.e. exactly one terminating `0` as the last token, and every token goes through `parse_lit`. A line without its `0` (`2`, `d 1 2`, `d`, a truncated last line) or with any token after the `0` (`2 0 3`, `2 0 junk`, `2 0 -2147483648`, `0 2 0`, `0 0`) is `DRAT Parse Error`, exit 2. Before: the unterminated line was a step, tokens after the first `0` were not parsed, and a leading `0` was skipped (`0 2 0` was the lemma `2`) | `tests/kernel_cli.rs`: `drat_line_without_terminating_zero_is_an_input_error`, `drat_tokens_after_terminating_zero_are_input_errors` (both failed on the old parser with exit 0 `VERIFIED`), control `strict_drat_grammar_still_accepts_well_formed_lines` |
| `is_rup` target (row 7a/7f) | **validation order.** The whole target is range-checked before the assumption loop, so a complementary pair (or any conflict) can no longer return `true` before a later out-of-range literal is seen. Before: `is_rup(2, [[1,2]], [1,-1,0])` was `true` | unit test `is_rup_rejects_out_of_range_target_literal_in_any_position` (failed on the old code with that target) |

What this means for the Lean model:

* Parsing is still not modeled (rows 5–6). The parser change only removes accepted proof texts. [R] On a
  well-formed line `[d] l1 … lk 0` the old and new parsers build the same step, so every text the new parser
  accepts yields the same step list as before. Wrong if some well-formed line was parsed differently by the old
  parser (none found by reading both).
* `is_rup`'s accept set on in-range targets is **unchanged** [R]: for an in-range target the new pre-check never
  fires, and the per-literal range check it replaced was never taken; the rest of the function is identical.
  Only out-of-range targets after a conflict change (`true` → `false`). These are unreachable from the CLI,
  because `verify` sizes `num_vars` over all proof literals (row 7f). The Lean `rupCheck` has no range checks, so
  the Lean model is unaffected.
* Differential check: the 1500 cases of §3 (same files) re-run on the new **debug** binary give the same verdict
  as the old Rust binary in 1500/1500 (699 accept / 801 reject, 0 accepted satisfiable). Since the old verdicts
  agreed with Lean `verifyImpl 100` in 1500/1500, and neither the Lean file nor the cases changed, Lean was not
  re-run. This includes the CaDiCaL `--no-binary` proofs, so they still parse under the strict grammar.
* Kani: `cargo kani --harness <h>` run one at a time under `ulimit -v 25000000` (Kani 0.68.0 / CBMC 6.11.0), all exit 0:
  `prove_is_rup_safety_and_bounded_soundness` (6 s), `prove_is_rup_sound_3v_3c_2l` (46 s),
  `prove_is_rup_no_panic_arbitrary_literals` with the **target extended to length ≤ 3** (arbitrary `i32`
  literals, 2 clauses of ≤ 2, `num_vars = 3`; 215 s). Calibration: with the target pre-check removed, that
  harness fails (`out-of-range target literal accepted`, exit 1). Bounds stay as stated: 3 variables, targets
  ≤ 3 literals; longer targets, `verify()` and the parsers are covered by tests only.

## 0. What is checked, and how

| Item | Evidence |
|---|---|
| Toolchain | `leanprover/lean4:v4.36.0` (commit 611c117b), pinned in `xiryu-proof/lean-toolchain`; installed with elan |
| Check | `lean xiryu-proof/XiryuSoundness.lean` (README command, repo root) → exit 0; `cd xiryu-proof && lean XiryuSoundness.lean` → exit 0 |
| Axioms | every theorem: `[propext, Quot.sound]` (`evalLit_neg`: none). No `sorryAx`, no custom axiom |
| Enforcement | `set_option warningAsError true` (a `sorry` fails the check) + `#assert_std_axioms` (fails unless the axioms are a subset of {propext, Quot.sound, Classical.choice}) |
| Calibration | `sorry` → exit 1; custom `axiom cheat : False` used by `xiryu_kernel_sound` → exit 1 (`depends on non-standard axiom cheat`); unsound model mutants (out-of-fuel = accept; "first unassigned literal is a unit") → exit 1. Without `warningAsError`, a `sorry` gave **exit 0** with only a warning, so the original README check could not catch `sorry` by exit code |

The original file did **not** check on v4.36.0 (7 errors): `lemma` is not a Lean 4 core keyword (line 29),
which then cascaded into 4× `Unknown identifier evalLit_neg`, and 2× `don't know how to synthesize
placeholder` at `evalCNF v (_ :: _)` (line 133). After fixing those, `simp [evalCNF, hc, hf]` left an unsolved goal.
Fix: `lemma`→`theorem`, named the case variables (`@step_add f c ...`), and replaced the `simp` with
`simp only [evalCNF, List.all_cons, hc, Bool.true_and]; exact hf`. No theorem statement changed.
[U] whether the original checked on some older toolchain. [R] `lemma` comes from Mathlib/Batteries, so the
original never checked with "Lean 4 core only".

## 1. What the Lean file proves

* **Part 1 (original, lines 1–164):** `xiryu_kernel_sound : ValidProof f steps → ∀ v, evalCNF v f = false`.
  `ValidProof` is an inductive *relation* (a derivation exists). It does not mention any algorithm.
* **Part 2 (added, lines 166–496):** Lean functions that mirror the Rust algorithm step for step
  (`scanClause`, `sweep`, `propagate`, `rupCheck`, `swapRemove`, `deleteClause`, `verifySteps`,
  `verifyImpl`), plus
  `verifyImpl_sound : verifyImpl fuel db steps = true → ∀ v, evalCNF v db = false` (any `fuel`), with
  `rupCheck_sound : rupCheck fuel f c = true → IsRUP f c` as the bridge to Part 1.
  Non-vacuity: 6 `example … := by decide` (accepts a real proof, rejects use-after-delete, a non-RUP
  empty clause, a proof with no empty clause, a lemma that does not follow from a satisfiable formula; accepts a tautological lemma).
* **Not machine-checked:** that the Lean functions of Part 2 *are* the Rust functions. That link is
  the table below plus a differential test (§3).

## 2. Item-by-item correspondence

| # | Lean (XiryuSoundness.lean) | Rust (main.rs) | Verdict | Evidence / notes |
|---|---|---|---|---|
| 1 | `Lit` = `{var : Nat, pos : Bool}` (l.21); `Lit.neg` flips `pos` (l.26) | `type Lit = i32` (l.5); negation is `-lit` (l.111) | **mismatch at one value** | Rust `-i32::MIN` overflows. Debug build: panic, exit 101 (`sat1.cnf` + `-2147483648 0`). Release build: wraps, then `REJECTED`, exit 1. Positive literal `+2^31` can't be parsed (`"2147483648"` overflows `i32`), so a wrongly-signed assumption `¬x` only satisfies clauses and never helps UP. **[R] not a soundness hole.** Wrong if some clause could contain `+x` for x = 2^31 |
| 2 | Variable 0 allowed (`Var := Nat`) | 0 is the clause terminator (l.34, l.74); `var == 0` → `return false` (l.108, l.125) | match (Rust is narrower) | Rust literals are never 0 |
| 3 | `evalLit v l = (v l.var == l.pos)` (l.33) | `lit > 0` ↔ positive (l.98, l.128) | match | |
| 4 | `Clause := List Lit`, `CNF := List Clause` (l.29–30), duplicates/tautologies allowed | `Vec<i32>`, `Vec<Clause>` (l.6), same | match | |
| 5 | DIMACS → `CNF`: **not modeled** | `parse_cnf` (l.14–49) | **not modeled** | Lines starting `c` skipped (l.21); `p cnf` header: var count used only as a lower bound; **clause count never checked**; any other tokens on the header line are dropped (l.24–31); `0` ends a clause, so a lone `0` is an **empty clause** (l.34–35); a last clause without `0` is still kept (l.45–47). See risk R1 |
| 6 | DRAT text → `List ProofStep`: **not modeled** | `parse_drat` (l.51–87) | **not modeled** | *(Superseded after `cba0a97`: strict `[d] lit* 0` grammar, see the status update at the top. As of `6d4c9d7`:)* One step per line; `d` must be the first token (l.63); tokens after the first `0` on a line are **silently ignored** (l.74–76); a line with no `0` is still a step; binary DRAT fails (UTF-8 read or token parse, exit 2). Ignoring tokens only drops lemmas, so it is sound **[R]** (wrong only if a dropped token could change the meaning of a *kept* step, which it cannot) |
| 7 | `IsRUP f c := DerivesContra f (c.map neg)` (l.93), relational | `is_rup` (l.90–156), algorithmic | **Part 1: not modeled. Part 2: modeled + proved** | `rupCheck` (l.327) mirrors the algorithm. `rupCheck_sound` proves `rupCheck = true → IsRUP` |
| 7a | `rupCheck` complement test → `contra_lit` | assumption loop (l.106–114): assign `-lit`, `Err` (opposite already set) → `true` | match | tautological lemma accepted in both (`example` l.469) |
| 7b | `scanClause` (l.195): satisfied if any literal ∈ p; else filter not-false literals: `[]`→conflict, `[u]`→unit, else skip | inner scan (l.118–151): `satisfied` + `break`; `unassigned_count` counts **with multiplicity**; 0 → `return true`; 1 → assign | match | `[u,u]` with u unassigned is **not** a unit in either (count 2 / filter `[u,u]`). Rust stops at the first true literal. That only changes the count when the clause is satisfied anyway |
| 7c | `sweep` (l.249): a unit goes onto `p` right away, so the rest of the pass sees it | units assigned inside the same `for clause` pass (l.146) | match | |
| 7d | `propagate` (l.302) with `fuel`; out of fuel → `false` | `loop` until `!propagated` → `false` (l.116–155) | match up to fuel | [R] Rust's loop needs at most `num_vars+1` passes (each progressing pass assigns a fresh variable), so any fuel ≥ that agrees. Termination/completeness is **not** proved in Lean, only "accept ⇒ sound for every fuel" |
| 7e | assignment = `List Lit` of true literals | `assign: Vec<i8>` per variable (l.91) | match [R] | Equivalent while consistent. Rust keeps it consistent: an opposite assignment hits `Err`→`true` in the assumption phase, and a unit literal is unassigned by construction. Wrong if a unit could be assigned to an already-assigned variable (not possible at l.132–145) |
| 7f | (no range checks) | `var >= assign.len()` → `return false` (l.108–110, l.125–127) | Rust narrower | `verify` sizes `num_vars` over the CNF **and** all proof steps (l.163–173), so these branches are unreachable [R] |
| 7g | – | `assign_lit` returns the **same `Err`** for "out of range" (l.95–97) and "conflict" (l.99–101), and both callers turn `Err` into `return true` = **accept** (l.111–112, l.146–147) | **latent hazard** | Unreachable today, because of the range checks in 7f [R]. If those guards are removed or `num_vars` is undercounted, an out-of-range literal would count as a conflict and the lemma would be **accepted**. Not modeled in Lean |
| 8 | `ValidProof.step_add` (l.123): RUP against **current** `f`, then `c :: f` | l.177–184: `is_rup(num_vars, &clauses, …)` on the current vector, then `push` | match | Part 2 `verifySteps` (l.377) uses `db ++ [c]` like `push`. Lean add-at-front vs Rust push-at-end only changes clause order, and soundness does not depend on order (`sweep_sound` holds for any `cs ⊆ f`) |
| 9 | `step_del` (l.126): `f.erase c`, exact list equality, first occurrence; nothing removed if absent | l.186–190: `position(|c| c == &clause)` (exact `Vec` equality, **order-sensitive**) + `swap_remove`; absent → nothing removed | match (multiset) | Part 2 models `swap_remove` (`swapRemove` l.342) and proves the result is a subset of the database (`deleteClause_subset`). Observed: `d 2 1 0` does **not** delete clause `1 2 0` (`ex_perm.drat`, exit 0, the later `1 0` still passes because `1 2` is still there). [U] drat-trim deletes regardless of literal order. That only affects completeness, never soundness |
| 10 | Deletion is checked against the current DB (each RUP check sees the deletions before it) | yes, same `clauses` vector | match | `ex_del.drat` (`1 0`,`d 1 0`,`0`) → REJECTED exit 1; Lean `example` l.461 → `false` |
| 11 | Final: `empty_in_cnf` (`[] ∈ f`) at **any** point, later steps ignored | `[]` in the input CNF → `Ok` at once (l.159–161); added `[]` that passes RUP → `Ok`, rest ignored (l.181–183); otherwise `Err("Proof ended without deriving empty clause")` (l.193) | match (Rust ⊆ Lean) | **Rust does require the empty clause** (`ex.cnf`+`1 0` only → REJECTED in the `example` l.465). Steps after `0` are not checked: `ex_after.drat` (`1 0`,`0`,`-1 0`) → exit 0. They must still parse (`ex_garbage.drat` → exit 2) |
| 12 | RAT: **not modeled** | **not implemented** (RUP only) | match (both RUP-only) | `ex_rat.drat` (`3 0`, a fresh variable, a valid RAT lemma) → `REJECTED: Step 1 failed RUP check`, exit 1. Completeness gap against the "DRAT" name, not a soundness gap |
| 13 | `xiryu_kernel_sound`: `∀ v, evalCNF v f = false` | `main` (l.196–231): exit 0 + `VERIFIED (UNSAT)` iff `verify` is `Ok` | match by reading | exit 1 = rejected, 2 = usage/parse/IO, 101 = panic (debug) |

## 3. Differential test (model ⇄ binary)

A throwaway differential script (not committed): 1500 random cases (seed 7;
2–5 variables, 2–16 clauses of width 1–3 incl. duplicate/tautological literals; proofs are either random
add/delete steps, some deletions with literals reordered, or CaDiCaL 1.7.3 `--no-binary` proofs, half of them mutated).
The release binary and Lean `#eval verifyImpl 100 …` on the same lists:

* Rust accepted 699 and rejected 801. Lean gave the **same verdict in 1500/1500** cases.
* Of the 699 accepted, a brute-force SAT check found **0 satisfiable** formulas.
* Harness check: when the Lean model's deletion is made a no-op, the harness reports **16 mismatches**, so it can detect divergence.
* **Limits:** small random instances, one seed; parsing edge cases (§2 rows 5–6) were not in the random set. This is evidence, not proof, that Part 2 matches the binary.

## 4. Soundness risks found (Rust accepts something it should not)

No case was found where the binary accepts a formula that is satisfiable **as parsed**. 0/1500 random cases;
the i32::MIN corner analysed in row 1 was tried and rejected.

**R1, DIMACS parsing (outside the Lean model): a lone `0` line, or a doubled `0`, is an empty clause, and the header clause count is not checked.** *(Fixed in Rust at `cf689c7`; see the status update at the top.)*

```
$ printf 'p cnf 2 1\n1 2 0\n0\n' > sat_trailing0.cnf ; : > empty.drat
$ xiryu-kernel sat_trailing0.cnf empty.drat ; echo $?
VERIFIED (UNSAT)
0
```
The header declares one satisfiable clause `(x1 ∨ x2)`, and the binary reports UNSAT with an empty proof.
Strict DIMACS reads that extra `0` as an empty clause, so as parsed the verdict is correct. The risk is
that a file that *disagrees with its own header* is accepted. That is the shape of a SATLIB file whose
`%` footer line was stripped (`%\n0\n`). With the `%` still in, the binary gives `CNF Parse Error`, exit 2.
[R] Relevant only if something upstream can emit such a file. `xiryu-forge/runner.py:_write_cnf` was **not** audited [U].
Suggested fix (for the Rust owner): reject when the parsed clause count ≠ the header count.

**R2, latent: the `assign_lit` error conflation (row 7g).** *(Fixed in Rust at `cf689c7`.)* Unreachable today, but if the range guards are
removed, out-of-range literals become "conflict ⇒ accept". Suggested fix: make out-of-range a hard
error separate from conflict.

**Not soundness, robustness:** `-2147483648` in a proof panics the **debug** binary (exit 101) *(fixed at `cf689c7`: rejected at parse, exit 2)*. `xiryu-forge/runner.py:7`
uses `target/debug`, and treats any non-zero exit as REJECTED. A huge header var count (`p cnf 10000000000 …`)
allocates that many bytes before checking [R, not run].

## 5. What the Lean proof does NOT guarantee about the Rust binary

1. That `main.rs` computes `verifyImpl`. The link is the table above plus differential testing. There is no extraction or refinement proof.
2. Parsing: DIMACS and DRAT text → lists (rows 5–6, R1), the `i32` encoding and overflow (row 1), I/O.
3. Termination, completeness, or that valid DRAT proofs are accepted. RAT is unsupported (row 12), deletions with reordered literals are ignored (row 9), binary DRAT is rejected.
4. Absence of panics or OOM. Kani covers only `is_rup` at small bounds (status update at the top); `verify()`, the parsers and OOM are not covered by Kani.
5. That the CNF is a faithful encoding of the `.xry` property (xiryu-forge compiler). "UNSAT" is about the CNF file only.
6. Rust compiler, std (`Vec::swap_remove`, `str::parse`), OS. Lean side: trust in the Lean kernel and `propext`/`Quot.sound`.

## 6. Inconsistencies between docs and code

* README.md:78 / README.ja.md:78 run `lean xiryu-proof/XiryuSoundness.lean` but pin no toolchain, and the original file did not check (`lemma` is Mathlib-only). Now `xiryu-proof/lean-toolchain` pins one, but elan reads it only when run from inside `xiryu-proof/` or via `lean +leanprover/lean4:v4.36.0 …`. README not edited (outside this task's ownership).
* File header "Lean 4 core only": true. The file now uses `import Lean`, which ships with the toolchain (needed for the axiom guard). No Mathlib/Lake.
* docs/architecture.en.md:14 "Its soundness is formally proved in Lean 4". Before this change the Lean proof covered only an abstract relation. Even now the Rust ↔ model link is informal (§5.1).
* README table "xiryu-kernel (DRAT)": the kernel checks **RUP only**. RAT lemmas are rejected (row 12).
