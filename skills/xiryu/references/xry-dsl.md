# `.xry` language reference (what the compiler actually accepts)

Source of truth: `xiryu-forge/bmc_compiler.py`. The parser is line-based and string-split based;
anything not listed here is rejected with `[xiryu] SPEC ERROR: <msg>` (exit 2, nothing verified).

## Lines

One directive per line. Leading/trailing spaces are ignored. A line whose first non-space char is `#`
is a comment. **No trailing comments** (`rule a # x` is a SPEC ERROR). Keywords are lowercase and must be
followed by a space.

| Directive | Meaning | Notes |
| :--- | :--- | :--- |
| `mode bmc` / `mode induction` / `mode ltl` | Verification mode | Default `bmc`. Any other word (e.g. `mode BMC`) is a SPEC ERROR. |
| `steps N` | Number of transitions N (states 0..N) | Default 0. Non-negative integer. `ltl` needs N ≥ 1. `induction` accepts 0. |
| `var x` | Boolean variable | Name: letters, digits, `_` (not first a digit); not `not`/`and`/`or`/`next`. A name may be declared once: a second `var`/`enum`/`int` with that name is a SPEC ERROR. |
| `enum s = a \| b \| c` | One-hot enum; exactly one value holds at each step | Referenced as `s==a`, `s!=a`. Values: letters, digits, `_`; at least one, at most 1024; duplicates are a SPEC ERROR. |
| `int c lo..hi` | Bounded integer, one-hot over lo..hi | Referenced as `c==2`, `c!=2`. `lo <= hi`, at most 1024 values (`hi - lo + 1 <= 1024`, else SPEC ERROR); negative bounds work (`int t -2..1`, `t==-2`). No arithmetic, no `<`, no `c==d`. |
| `init <expr>` | Clause at step 0 | |
| `rule <expr>` | Clause at **every** step 0..N | An assumption, not a checked property. No `next.`. |
| `trans <expr>` | Clause at steps t = 0..N-1; `next.x` means step t+1 | `next.` is allowed only here. |
| `forbid <lit> and <lit> ...` | Safety property: this conjunction must never hold | bmc/induction only, and required there. Conjunction of literals only, no `or`, no `next.`. Several `forbid` lines = "none of them may ever hold". |
| `eventually <lit> or <lit> ...` | LTL F(goal) | ltl only. |
| `always_eventually <lit> and ... -> <lit> or ...` | LTL G(trigger → F goal) | ltl only. Trigger: conjunction; goal: disjunction. |

A property that does not match the mode (`forbid` in ltl, `eventually` in bmc/induction), a bmc/induction
spec without `forbid` (including an empty file) and an ltl spec without `eventually`/`always_eventually`
are SPEC ERRORs. If `init` and the `rule`s contradict each other the result is `VACUOUS` (exit 3).

## Expressions (`init` / `rule` / `trans`)

Each expression becomes exactly **one clause**. Only these four shapes exist:

| Shape | Clause |
| :--- | :--- |
| `L` | L |
| `L1 or L2 or ...` | L1 ∨ L2 ∨ ... |
| `L1 and L2 ... -> R1 or R2 ...` | ¬L1 ∨ ¬L2 ∨ ... ∨ R1 ∨ R2 ∨ ... |
| `not (L1 and L2 and ...)` | ¬L1 ∨ ¬L2 ∨ ... (whole line must be `not ( ... )`) |

- `and` only on the left of `->` or inside `not ( ... )`. `rule a and b` is a SPEC ERROR: write two lines.
- `or` only on the right of `->` or in a plain disjunction. `not (a or b)` and `a or b -> c` are SPEC ERRORs.
- No other parentheses, no nesting, no `true`/`false`, no `<->`, no `xor`.
- Separators are literally ` and ` / ` or ` with spaces.
- Several lines with the same keyword are conjoined.

Literals: `x`, `not x`, `next.x`, `not next.x`, `s==v`, `s!=v`, `next.s==v`, `next.s!=v`, `not next.s==v`.
`next.not x` is a SPEC ERROR; write `not next.x`.
Every declared variable and every enum/int value is its own CNF variable, so any spelling is safe
(`enum a = _x | y` and `enum a_ = x | z`, or a `var s__v` next to `enum s`, do not interfere).

### Frame conditions are your job

A variable not constrained by any `trans` can change arbitrarily at every step. For "x keeps its value
unless ..." write both directions, and for `int`/`enum` one line per value (`ev` is the event):

```xry
# expect: VERIFIED (exit 0), Detail: VERIFIED UP TO 3 STEPS (BMC)
mode bmc
steps 3
int c 0..2
var ev
init c==0
trans not ev and c==0 -> next.c==0
trans not ev and c==1 -> next.c==1
trans not ev and c==2 -> next.c==2
trans ev and c==0 -> next.c==1
trans ev and c==1 -> next.c==2
trans ev and c==2 -> next.c==2
rule ev -> c==0
forbid c==2
```
Here `ev` can only happen while `c==0`, so `c` never reaches 2. Delete `trans not ev and c==1 -> next.c==1`
and the same file gives VIOLATION: without that frame line `c` can jump from 1 to 2 on its own.

### Terminal states in ltl

bmc and induction check every depth 0..N separately, so a state without a successor does not hide
safety violations reached before it. In ltl, a run that deadlocks is not infinite and is never a
counterexample: give terminal states a self-loop (`trans s==done -> next.s==done`) if such runs should count.

## Verified examples

Each block below is run with `python3 "$XIRYU/xiryu.py" check <file>`; the `# expect:` line is the observed result.

Static policy (`steps 0`):
```xry
# expect: VERIFIED (exit 0), Detail: VERIFIED UP TO 0 STEPS (BMC)
steps 0
var is_guest
var is_admin
var can_delete_db
rule not (is_guest and is_admin)
rule can_delete_db -> is_admin
forbid is_guest and can_delete_db
```

Bounded workflow with an enum (finds a 2-step bug):
```xry
# expect: VIOLATION (exit 1), trace: st==draft | st==submitted | st==paid
mode bmc
steps 3
enum st = draft | submitted | paid
var approved
init st==draft
init not approved
trans st==draft -> next.st==draft or next.st==submitted
trans st==submitted -> next.st==submitted or next.st==paid
trans st==paid -> next.st==paid
trans approved -> next.approved
trans next.approved -> st==submitted
forbid st==paid and not approved
```
The trace ends at the shallowest violating step (here Step 2, a payment without approval), even with `steps 3`.

k-induction with a helper invariant added as a second `forbid` (see interpreting-results.md):
```xry
# expect: VERIFIED (exit 0), Detail: INFINITE-STEP VERIFIED (k-Induction)
mode induction
steps 1
var armed
var fired
init not armed
init not fired
trans next.armed -> armed
trans next.fired -> armed
forbid fired
forbid armed
```
Without the helper (`forbid armed`) the same spec is INCONCLUSIVE:
```xry
# expect: INCONCLUSIVE (exit 3), trace includes: armed | armed | fired
mode induction
steps 1
var armed
var fired
init not armed
init not fired
trans next.armed -> armed
trans next.fired -> armed
forbid fired
```
Its CTI starts in `armed`, which violates `init`: the state is unreachable, so the helper is the right fix.

Contradictory constraints:
```xry
# expect: VACUOUS (exit 3)
mode bmc
steps 2
enum st = draft | paid
init st==draft
rule st==paid
forbid st==paid
```

LTL livelock:
```xry
# expect: VIOLATION (exit 1), trace with [LOOP START]
mode ltl
steps 4
enum status = draft | review | approved | rejected
init status==draft
trans status==draft -> next.status==draft or next.status==review
trans status==review -> next.status==review or next.status==approved or next.status==rejected
trans status==approved -> next.status==approved
trans status==rejected -> next.status==rejected
always_eventually status==review -> status==approved or status==rejected
```
Removing `next.status==review or ` from the review line gives VERIFIED with
`Detail: NO LASSO WITHIN 4 STEPS (bounded LTL)` (bounded, see interpreting-results.md).
