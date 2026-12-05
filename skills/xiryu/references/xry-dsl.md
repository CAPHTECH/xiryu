# `.xry` language reference (what the compiler actually accepts)

Source of truth: `xiryu-forge/bmc_compiler.py`. The parser is line-based and string-split based;
anything not listed here is rejected (Python traceback) or, worse, silently misread.

## Lines

One directive per line. Leading/trailing spaces are ignored. A line whose first non-space char is `#`
is a comment. **No trailing comments** (`rule a # x` → `Undefined variable: a # x`). Keywords are
lowercase and must be followed by a space.

| Directive | Meaning | Notes |
| :--- | :--- | :--- |
| `mode bmc` / `mode induction` / `mode ltl` | Verification mode | Default `bmc`. **Any other word (e.g. `mode BMC`) silently runs bmc.** |
| `steps N` | Number of transitions N (states 0..N) | Default 0. `ltl` needs N ≥ 1 (else `ValueError`). `induction` accepts 0. |
| `var x` | Boolean variable | Duplicates are ignored. |
| `enum s = a \| b \| c` | One-hot enum; exactly one value holds at each step | Referenced as `s==a`, `s!=a`. |
| `int c lo..hi` | Bounded integer, one-hot over lo..hi | Referenced as `c==2`, `c!=2`. No arithmetic, no `<`, no `c==d`. |
| `init <expr>` | Clause at step 0 | |
| `rule <expr>` | Clause at **every** step 0..N | An assumption, not a checked property. No `next.` (crashes: step N+1 does not exist). |
| `trans <expr>` | Clause at steps t = 0..N-1; `next.x` means step t+1 | Without `next.` it constrains steps 0..N-1 only. |
| `forbid <lit> and <lit> ...` | Safety property: this conjunction must never hold | bmc/induction only. Conjunction of literals only, no `or`, no `next.`. Several `forbid` lines = "none of them may ever hold". |
| `eventually <lit> or <lit> ...` | LTL F(goal) | ltl only. |
| `always_eventually <lit> and ... -> <lit> or ...` | LTL G(trigger → F goal) | ltl only. Trigger: conjunction; goal: disjunction. |

Silently ignored combinations: `forbid` in `mode ltl`; `eventually`/`always_eventually` in bmc/induction.
A bmc/induction spec with **no `forbid` at all prints VERIFIED** (the empty property is "proved"),
and so does an empty file.

## Expressions (`init` / `rule` / `trans`)

Each expression becomes exactly **one clause**. Only these four shapes exist:

| Shape | Clause |
| :--- | :--- |
| `L` | L |
| `L1 or L2 or ...` | L1 ∨ L2 ∨ ... |
| `L1 and L2 ... -> R1 or R2 ...` | ¬L1 ∨ ¬L2 ∨ ... ∨ R1 ∨ R2 ∨ ... |
| `not (L1 and L2 and ...)` | ¬L1 ∨ ¬L2 ∨ ... (whole line must be `not ( ... )`) |

- `and` only on the left of `->` or inside `not ( ... )`. `rule a and b` crashes: write two lines.
- `or` only on the right of `->` or in a plain disjunction. `not (a or b)` and `a or b -> c` crash.
- No other parentheses, no nesting, no `true`/`false`, no `<->`, no `xor`.
- Separators are literally ` and ` / ` or ` with spaces; `->` may omit spaces.
- Several lines with the same keyword are conjoined.

Literals: `x`, `not x`, `next.x`, `not next.x`, `s==v`, `s!=v`, `next.s==v`, `next.s!=v`, `not next.s==v`.
`next.not x` is **invalid** (crashes with `Undefined variable: not x`); write `not next.x`.
Avoid names containing spaces, `==`, `!=`, `->`, or `__` (enum values are stored as `s__v`).

### Frame conditions are your job

A variable not constrained by any `trans` can change arbitrarily at every step. For "x keeps its value
unless ..." write both directions, and for `int`/`enum` one line per value (fragment; `ev` is the event):

```
trans not ev and c==0 -> next.c==0
trans not ev and c==1 -> next.c==1
trans ev and c==0 -> next.c==1
```

### Every state needs a successor (no deadlocks)

bmc and induction only consider paths that can be extended to exactly `steps` transitions. If some
state has no allowed successor, violations reachable only through it are **not reported**, and a
larger `steps` can turn a VIOLATION into VERIFIED. Give terminal states a self-loop
(`trans s==done -> next.s==done`). In ltl, deadlocked runs are not infinite, so they are ignored too.

## Verified examples

Each block below was run with `python3 "$XIRYU/xiryu.py" check <file>`; the `# expect:` line is the observed result.

Static policy (`steps 0`):
```xry
# expect: VERIFIED (exit 0)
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
# expect: VIOLATION (exit 1)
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
Trace printed: `Step 0: st==draft` / `Step 1: st==submitted` / `Step 2: st==paid` (a payment without approval),
possibly with extra steps after the violation.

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
Without the last line the same file gives a VIOLATION whose Step 0 is `armed` (violates `init`): a spurious CTI.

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
Removing `next.status==review or ` from the review line gives `LIVENESS VERIFIED (LTL Lasso-Free)` (bounded, see interpreting-results.md).
