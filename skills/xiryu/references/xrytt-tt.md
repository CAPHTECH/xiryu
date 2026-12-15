# `.xrytt` proofs with `xiryu-tt`

Source of truth: `xiryu-kernel/src/bin/xiryu-tt.rs` and `xiryu-forge-rs/src/tt_bridge.rs`.
Run standalone `.xrytt` files: `"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove file.xrytt` (e.g. `examples/poc_theorem/add_zero.xrytt`, `examples/tt_universal/universal_invariants.xrytt`, `examples/poc_tt_bridge/macro_laws.xrytt`).
Run boolean, bounded-`Nat` & declarative macro proof synthesis & certification:
`"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove (--equiv | --implies) "<lhs>" "<rhs>" [--nat-var NAME=LO..HI ...] [--domain DOMAIN_OR_TOML] [--name NAME] [-o OUT.xrytt]`.

## File format

- A sequence of `(def <name> <Type> <term>)`. Every def needs a body: there are **no axioms/postulates**
  (`(def ax T)` → `Expected ')' after def`).
- Defs are checked in order; a def can use earlier defs, which unfold definitionally (computation works
  through them, e.g. `(App add Zero n)` reduces to `n` for the `add` below).
- `;` starts a comment to end of line. Any non-numeric bare token is a variable name.

## Terms

Core forms and surface shorthands (desugared at parse time):

| Form | Meaning |
| :--- | :--- |
| `(Type 0)`, `(Type 1)` … | universes; `Nat : (Type 0)`, `(Type n) : (Type n+1)` |
| `(Pi x A B)` | dependent function type ∀x:A. B |
| `(Pi ((x A) (y B)) body)` | multi-binder shorthand for nested `Pi` |
| `(-> A1 A2 ... R)` | non-dependent function arrow shorthand: `(Pi x A1 (Pi y A2 ... R))` with internal binder names that no user name can refer to (a def named `_` inside `R` stays the def) |
| `(Lam x A body)` / `(Lam ((x A) (y B)) body)` | λ-abstraction (single or multi-binder) |
| `(App f a)` / `(App f a1 a2 ...)` | single- or multi-argument application (`(App (App f a1) a2) ...`) |
| `Nat`, `Zero`, `(Succ n)`, `0`..`1024` | natural numbers (decimal literals with value 0..1024 desugar to the builtin `Zero`/`Succ`, whatever defs are named `Zero`/`Succ`; leading zeros are accepted, `007` = 7) |
| `(NatRec P base step n)` | induction/recursion; `P : (Pi k Nat (Type u))`, `base : (App P Zero)`, `step : (Pi k Nat (Pi ih (App P k) (App P (Succ k))))`; result `(App P n)` |
| `(Eq A x y)` | equality type, lives in the universe of `A` |
| `(Refl A x)` | proof of `(Eq A x x)` |
| `(EqRec A x P px y e)` | transport: `P : (Pi z A (Type u))`, `px : (App P x)`, `e : (Eq A x y)`; result `(App P y)` |

Reduction: beta, `NatRec` on `Zero`/`Succ`, `EqRec` on `Refl`, and unfolding of defs. No eta, no
other built-in types (no Bool, Sigma, Empty, inductive definitions).

## Output

- Success: `QED [name]` per def, then `VERIFIED (ALL THEOREMS QED)`, exit 0.
- Failure: `REJECTED [name]: Type mismatch: expected: ... actual: ...` (or `Unbound var: x`,
  `Expected Pi type in App ...`, `NatRec motive must ...`, `EqRec motive must ...`, `duplicate definition`,
  `Universe level overflow`, `Parse error: Expected ')'`), exit 1.
  Only the first failing def causes `REJECTED`, and `xiryu prove` still prints earlier `QED [name]`
  lines before the `REJECTED` line.
  Terms in errors are pretty-printed in surface S-expression syntax (e.g. `(Eq Nat (App add m 0) m)`),
  with concrete `Nat` values displayed in decimal (`0`, `4`, `5` instead of `(Succ ...)`). On `Type mismatch`,
  when either term reduces further, an extra `(normalizes to: ...)` hint is printed (display only, never used
  for checking). The hint is bounded: after 10000 reduction steps it reads `(partially normalized: ...)`, and it is
  omitted when a term would exceed 1000 nodes. Passing a 2-argument
  path-indexed motive to `EqRec` produces a `1-argument motive` hint reminding you to use `(Lam z A <body_type>)`.
- Unreadable file or `xiryu-tt` not built: one line `[xiryu] ERROR: ...` on stderr, exit 2 (not a REJECTED proof).
  `xiryu-tt` itself exits 2 (no verdict) on usage / IO errors, on a proof with no `(def ...)`, and on an internal limit (fresh-name counter
  overflow, `ERROR: internal error: ...`); `prove` reports that as
  `[xiryu] ERROR: xiryu-tt stopped without a verdict (exit 2): ...`, exit 2.

## Templates (each block was run through `prove`; result shown in the first comment)

Symmetry and an induction proof with congruence (`EqRec` with motive `λw. Succ(lhs) = Succ(w)`):
```lisp
; expect: VERIFIED (exit 0): QED [add] QED [eq_sym] QED [add_one_right]
(def add
  (-> Nat Nat Nat)
  (Lam ((x Nat) (y Nat))
    (NatRec (Lam _ Nat Nat) y (Lam ((_ Nat) (ih Nat)) (Succ ih)) x)))

(def eq_sym
  (Pi ((a Nat) (b Nat) (e (Eq Nat a b))) (Eq Nat b a))
  (Lam ((a Nat) (b Nat) (e (Eq Nat a b)))
    (EqRec Nat a (Lam w Nat (Eq Nat w a)) (Refl Nat a) b e)))

(def add_one_right
  (Pi n Nat (Eq Nat (App add n 1) (Succ n)))
  (Lam n Nat
    (NatRec
      (Lam k Nat (Eq Nat (App add k 1) (Succ k)))
      (Refl Nat 1)
      (Lam ((k Nat) (ih (Eq Nat (App add k 1) (Succ k))))
        (EqRec Nat
          (App add k 1)
          (Lam w Nat (Eq Nat (Succ (App add k 1)) (Succ w)))
          (Refl Nat (Succ (App add k 1)))
          (Succ k)
          ih))
      n)))
```

Recipe: state the theorem as a `Pi`; for induction on `n` write `(NatRec P base step n)` where `P` is the
theorem body as a `Lam` over `k`; when the goal after one `Succ` is `Succ a = Succ b` and `ih : a = b`,
use the congruence `EqRec` shown above. Transitivity: `(EqRec A y (Lam w A (Eq A x w)) p_xy z p_yz)`.

A false statement is rejected (expected):
```lisp
; expect: REJECTED (exit 1): REJECTED [two_eq_one]: Type mismatch
(def two_eq_one (Eq Nat 2 1) (Refl Nat 1))
```

## Binders, duplicate defs, empty files

Binders are alpha-renamed internally at parse time (`x;N`) so no user token can capture or collide
with a binder, and a `Pi`/`Lam` variable that reuses a def name always refers to the binder rather than
unfolding the def. In error messages, internal suffixes are stripped for display (`m` instead of `m;109`),
and binders that share a name within one printed term are shown as `name#1`, `name#2`, ...
The numbering is per printed term: `x#1` on the `expected:` line need not be the `x#1` on the `actual:` line.

A second def with the same name is rejected (redefinition would change earlier statements):
```lisp
; expect: REJECTED (exit 1): REJECTED [a]: duplicate definition
(def a Nat Zero)
(def a Nat (Succ Zero))
```

A file with no defs (empty, whitespace or comments only, or an empty stdin) checks nothing, so it gets no
verdict: `xiryu-tt` prints `ERROR: no definitions to check (no verdict)` and exits 2, and `prove` reports
`[xiryu] ERROR: xiryu-tt stopped without a verdict (exit 2): ERROR: no definitions to check (no verdict)`, exit 2.
On VERIFIED, still check that the `QED [name]` lines you expect are present:
```lisp
; expect: ERROR (exit 2): no definitions to check (no verdict)
```

Other limits: a universe level that would overflow is rejected (`Universe level overflow`). Very deeply
nested terms (e.g. 200,000 nested `Succ`) overflow the checker's stack; the process aborts and `prove`
reports `REJECTED`, exit 1 (it is never accepted).

## Unbounded Universal Inductive Proofs (`examples/tt_universal/universal_invariants.xrytt`)

While `.xry` and declarative `.dsl` specs check finite-domain state transitions via SAT + DRAT (`xiryu-kernel`), standalone `.xrytt` proofs in `xiryu-tt` discharge **unbounded** $\forall n \in \mathbb{N}$ algebraic and order invariants via `NatRec` and `EqRec` with zero upper bounds or finite-table clamping:

```bash
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove "$XIRYU/examples/tt_universal/universal_invariants.xrytt"
```

`examples/tt_universal/universal_invariants.xrytt` machine-checks three universal distributed/financial system families across all natural numbers (`Pi ... Nat`):
1. **Unbounded Ledger Conservation**: `add_assoc`, `add_comm`, `ledger_transfer_conservation` (additive reassociation `((rem + amt) + recv) = (rem + (recv + amt))`), plus `pred_nat`, `sub_nat`, `sub_add_cancel` (`(rem + amt) - amt = rem` by `NatRec` induction on `amt`), and `ledger_debit_credit_conservation` (`((rem + amt) - amt) + (recv + amt) = (rem + amt) + recv`, modeling genuine `sub_nat` sender debit + receiver credit conservation for all `rem, amt, recv : Nat`).
2. **Unbounded Fencing-Token / Lamport Clock Strict Order**: `le_refl`, `lt_irrefl`, and `epoch_step_strict` (`n < Succ n` for all `n : Nat`).
3. **Unbounded Join-Semilattice Version Merge (`max_nat`)**: `max_nat_idempotent`, `max_nat_comm`, `max_nat_assoc`, `le_max_left`, and `le_max_right`.

## Boolean, Bounded-`Nat` & Declarative Macro Proof Bridge (`prove --equiv` / `prove --implies`)

`xiryu-forge-rs/src/tt_bridge.rs` connects `.xry` propositional formulas, bounded-`Nat` arithmetic (`--nat-var`), and declarative `.toml` DSFL macros directly to `xiryu-tt`:

```bash
XIRYU="${XIRYU:-${XIRYU_HOME:?set XIRYU_HOME to the xiryu checkout}}"
# Propositional boolean equivalence / implication (exit 0: QED + VERIFIED)
"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove --equiv "not (a and b)" "not a or not b" --name de_morgan_and
"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove --implies "a and (a -> b)" "b" --name modus_ponens

# Expand declarative DSFL [exprs.*] and propositional [properties.*] macros over boolean flags, and emit standalone .xrytt
# (free identifiers in expanded macros are independent propositional boolean atoms; one-hot state_machine constraints are checked by `check --domain`)
"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove --equiv "require_before(paid, approved)" "forbid_flag(paid) when not approved" \
  --domain workflow --name workflow_require_before_law -o /tmp/law.xrytt
"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove /tmp/law.xrytt

# Range-premised bounded-Nat arithmetic & int-macro proofs (--nat-var NAME=LO..HI, repeatable)
"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove --implies "2 * q1 > n and 2 * q2 > n" "q1 + q2 > n" \
  --nat-var n=1..5 --nat-var q1=0..5 --nat-var q2=0..5 --name quorum_overlap
"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove --equiv "no_single_point_of_failure(replicas) when prod" "not prod or replicas >= 2" \
  --domain config_policy --nat-var replicas=0..5 --name replica_quorum_safe

# Shipped multi-theorem bundle (prelude + inductive Nat lemmas + boolean, bounded-Nat & domain macro laws)
"$XIRYU/xiryu-forge-rs/target/release/xiryu" prove "$XIRYU/examples/poc_tt_bridge/macro_laws.xrytt"
```

How it works and what is supported:
- **Syntax, Two-Sorted (`Bool` vs `Nat`) Typing & Macro Expansion:**
  - **Boolean formulas**: `true`, `false`, `not` / `!`, `and`, `or`, `->`, `<->`, parentheses, with **at most 6** free boolean parameters (`MAX_BOOL_PARAMS = 6`) when `--nat-var` is not used, and maximum true formula nesting depth `64` (`MAX_FORMULA_DEPTH = 64`; flat associative `and`, `or`, and `<->` chains do **not** count toward the 64-level cap, while `not`/`!`, parentheses, `->`, comparisons, operator switches, and macro calls increment depth). Chained comparisons (`a == b == c`) are rejected with `exit 2`. Use `<->` (or `not (... <-> ...)`) for unconstrained boolean equivalence/XOR: boolean `==` and `!=` require **both** operands to be statically known `Bool` (`true`/`false`, compound boolean formulas, variables directly constrained by top-level boolean connectives, `type = "flag"` / `type = "expr"` macro parameters, or `flag:`-prefixed `type = "state_or_flag"` macro arguments); untyped `x == y`, unprefixed `state_or_flag` arguments without `flag:`, and `state`/`enum` comparisons exit `2`.
  - **Bounded `Nat` arithmetic (`--nat-var NAME=LO..HI`, repeatable)**: requires `0 <= LO <= HI <= 16` (`MAX_NAT_BOUND = 16`, valid identifier without `__`, duplicates, reserved tokens, or domain macro name collisions) and enforces total case-split domain $2^b \cdot \prod (hi_i - lo_i + 1) \le 256$ (`MAX_TOTAL_CASES = 256`; `exit 2` if exceeded). Enables non-negative integer literals `0..64` (`MAX_NAT_LITERAL = 64`), arithmetic `+` and `*` (capped at unary Peano value `1024`, `MAX_PEANO_VALUE = 1024`), `Nat` comparisons `==`, `!=`, `<`, `<=`, `>`, `>=` (`Nat -> Nat -> Bool`), and `type = "int"` declarative macro parameters (such as `config_policy`'s `no_single_point_of_failure(replicas)`). Enforces strict two-sorted separation (`Bool` vs `Nat`: mixing `Nat` in boolean contexts or `Bool`/undeclared identifiers in `Nat` arithmetic/comparisons exits `2`). **Subtraction `-` and negative integer literals on `Nat` are rejected with `exit 2`** (`subtraction on Nat is not supported in prove (Nat subtraction truncates at 0); rewrite 'a - b <= c' as 'a <= b + c'`).
  - **CLI hygiene & `--domain`**: Inline `#` comments inside CLI `<lhs>`/`<rhs>` formula strings and control/newline characters in `<lhs>`, `<rhs>`, `--domain`, `--name`, or `--nat-var` exit `2`. With `--domain <domain_or_toml>` (declarative `.toml` DSFL or built-in template `workflow` / `state_machine` / `protocol` / `cluster` / `config_policy` / `db_migration`; Python DSFLs such as `approval_flow` exit `2`), expands `[exprs.*]` and state-level `[properties.*]` macros (`kind` in `"forbid"`, `"assume"`, `"init"`, where `forbid` expands to `not (<bad_expr>)`), treating free boolean identifiers as independent propositional boolean atoms.
- **Prelude & Range-Premised Universal `NatRec` Synthesis:** Booleans are encoded over `Nat` (`Zero` = `false`, `Succ Zero` = `true`, normalized via `b2n : (-> Nat Nat)`) alongside bounded-`Nat` arithmetic and comparisons in the prelude (`b2n`, `bnot`, `band`, `bor`, `bimp`, `biff`, `bxor`, `add`, `mul`, `le_nat`, `eq_nat`, `ne_nat`, `lt_nat`, `ge_nat`, `gt_nat`, `add_zero_r`, `add_succ_r`, `bnot_b2n_involutive`). User parameter names colliding with prelude defs (`band`, `bor`, `b2n`, `mul`, etc.) or reserved tokens are α-renamed on `Pi`/`Lam` binders. Without `--nat-var`, `--equiv` proves `(Eq Nat lhs_tt rhs_tt)` and `--implies` proves `(Eq Nat (App band lhs_tt rhs_tt) lhs_tt)` over `(Pi ((p1 Nat) ...) ...)`. With `--nat-var`, `tt_bridge` proves universal `Nat` theorems **under explicit `LO <= x <= HI` range premises** `(Pi (...) (Eq Nat (App bimp B_all (App biff/bimp lhs_tt rhs_tt)) (Succ Zero)))` — where `B_all` checks `(App le_nat x_i hi_i)` and, when `lo_i > 0`, `(App band (App le_nat x_i hi_i) (App le_nat lo_i x_i))`, and prints `Assumed Nat bounds (theorem premise): ...` on stdout — establishing the formula for `x_i in lo_i..hi_i` without clamping `Nat` (unrolling each `Nat` variable across `0..hi_i` via nested `NatRec` and discharging `< lo_i` branches and the symbolic `> hi_i` tail `Succ^{hi_i+1} k` — where `B_all` reduces definitionally to `Zero` and `bimp Zero _` reduces definitionally to `(Succ Zero)` — via `(Refl Nat (Succ Zero))`), then certifies every definition in `xiryu-tt` (`QED [<name>]` + `VERIFIED (ALL THEOREMS QED)`).
- **Exit Codes:**
  - `0` (`[xiryu-tt] Result: VERIFIED`, `Assumed Nat bounds (theorem premise): ...` when `--nat-var` is active, `QED [<name>]`): valid across all cases and `xiryu-tt` certified the synthesized `.xrytt` proof (writes `-o OUT.xrytt` if requested).
  - `1` (`[xiryu-tt] Result: REJECTED`, `Counterexample: ...: lhs=..., rhs=...`): formula is not equivalent / implication fails (`-o` is not written).
  - `2` (`[xiryu] ERROR: ...` on stderr): `> 6` free boolean parameters (without `--nat-var`), `--nat-var` bounds outside `0 <= LO <= HI <= 16` or total case-split domain $2^b \cdot \prod (hi_i - lo_i + 1) > 256$, `Nat` literal `> 64` or Peano value `> 1024`, subtraction `-` or negative literals on `Nat`, `Bool`/`Nat` sort mixing, true formula nesting depth `> 64` (flat associative `and`/`or`/`<->` chains excluded), inline `#` comments or control/newline characters in CLI inputs, chained `==`/`!=` (`a == b == c`), untyped/non-boolean `==`/`!=` operands (`x == y` without `--nat-var`, unprefixed `state_or_flag` macro arguments without `flag:`, `state`/`enum` comparisons), temporal/container/state constructs (`state`, `state:`, temporal `eventually`/`always_eventually` macros), invalid CLI flag combinations (`<proof.xrytt>` combined with `--equiv`/`--implies`, or `--domain`/`--name`/`--nat-var`/`-o` without `--equiv`/`--implies`), or Python DSFL passed to `--domain`.
