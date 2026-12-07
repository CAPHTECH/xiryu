# `.xrytt` proofs with `xiryu-tt`

Source of truth: `xiryu-kernel/src/bin/xiryu-tt.rs` and `xiryu-forge/tt_bridge.py`.
Run standalone `.xrytt` files: `python3 "$XIRYU/xiryu.py" prove file.xrytt` (e.g. `examples/poc_theorem/add_zero.xrytt`, `examples/poc_tt_bridge/macro_laws.xrytt`).
Run boolean / declarative macro proof synthesis & certification:
`python3 "$XIRYU/xiryu.py" prove (--equiv | --implies) "<lhs>" "<rhs>" [--domain DOMAIN_OR_TOML] [--name NAME] [-o OUT.xrytt]`.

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
  Only the first failing def causes `REJECTED`, and `xiryu.py prove` still prints earlier `QED [name]`
  lines before the `REJECTED` line.
  Terms in errors are pretty-printed in surface S-expression syntax (e.g. `(Eq Nat (App add m 0) m)`),
  with concrete `Nat` values displayed in decimal (`0`, `4`, `5` instead of `(Succ ...)`). On `Type mismatch`,
  when either term reduces further, an extra `(normalizes to: ...)` hint is printed (display only, never used
  for checking). The hint is bounded: after 10000 reduction steps it reads `(partially normalized: ...)`, and it is
  omitted when a term would exceed 1000 nodes. Passing a 2-argument
  path-indexed motive to `EqRec` produces a `1-argument motive` hint reminding you to use `(Lam z A <body_type>)`.
- Unreadable file or `xiryu-tt` not built: one line `[xiryu] ERROR: ...` on stderr, exit 2 (not a REJECTED proof).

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

A file with no defs (empty, or only comments) is VERIFIED vacuously; it proves nothing. Check that
the `QED [name]` lines you expect are present:
```lisp
; expect: VERIFIED (exit 0)
```

Other limits: a universe level that would overflow is rejected (`Universe level overflow`). Very deeply
nested terms (e.g. 200,000 nested `Succ`) overflow the checker's stack; the process aborts and `prove`
reports `REJECTED`, exit 1 (it is never accepted).

## Boolean & Declarative Macro Proof Bridge (`prove --equiv` / `prove --implies`)

`xiryu-forge/tt_bridge.py` connects `.xry` propositional formulas and declarative `.toml` DSFL macros directly to `xiryu-tt`:

```bash
# Propositional boolean equivalence / implication (exit 0: QED + VERIFIED)
python3 "$XIRYU/xiryu.py" prove --equiv "not (a and b)" "not a or not b" --name de_morgan_and
python3 "$XIRYU/xiryu.py" prove --implies "a and (a -> b)" "b" --name modus_ponens

# Expand declarative DSFL [exprs.*] and propositional [properties.*] macros over boolean flags, and emit standalone .xrytt
# (free identifiers in expanded macros are independent propositional boolean atoms; one-hot state_machine constraints are checked by `check --domain`)
python3 "$XIRYU/xiryu.py" prove --equiv "require_before(paid, approved)" "forbid_flag(paid) when not approved" \
  --domain workflow --name workflow_require_before_law -o /tmp/law.xrytt
python3 "$XIRYU/xiryu.py" prove /tmp/law.xrytt

# Shipped multi-theorem bundle (prelude + inductive Nat lemmas + boolean & domain macro laws)
python3 "$XIRYU/xiryu.py" prove "$XIRYU/examples/poc_tt_bridge/macro_laws.xrytt"
```

How it works and what is supported:
- **Syntax, Boolean Typing & Macro Expansion:** Accepts `true`, `false`, `not` / `!`, `and`, `or`, `->`, `<->`, parentheses, and **at most 6** free boolean parameters (`MAX_BOOL_PARAMS = 6`), with a maximum true formula nesting depth of `64` (`MAX_FORMULA_DEPTH = 64`; flat associative `and`, `or`, and `<->` chains do **not** count toward the 64-level nesting depth cap, while `not`/`!`, parentheses, `->`, `==`/`!=`, operator switches, and macro calls increment depth). Chained `==` / `!=` comparisons (`a == b == c`, `true == false == false`) are rejected as ambiguous with `exit 2`. Use `<->` (or `not (... <-> ...)`) for boolean equivalence/XOR over unconstrained propositional variables: `==` and `!=` are accepted **only** when **both** operands are statically known to be `Bool` (compound boolean formulas, `true`/`false`, variables directly constrained by top-level boolean connectives `not`/`!`/`and`/`or`/`->`/`<->` or bare top-level `<lhs>`/`<rhs>`, `type = "flag"` or `type = "expr"` macro parameters, or `flag:`-prefixed arguments to `type = "state_or_flag"` macro parameters), while untyped `x == y` (e.g. `x == y or y == z or x == z`), `==`/`!=` on unprefixed `type = "state_or_flag"` macro arguments (unless prefixed with `flag:`), or `state`/`enum`/`int` comparisons exit `2`. Inline `#` comments inside CLI `<lhs>`/`<rhs>` formula strings and control/newline characters (`\n`, `\r`, ASCII control chars) in `<lhs>`, `<rhs>`, `--domain`, or `--name` are rejected with `exit 2`. When `--domain <domain_or_toml>` is passed (declarative `.toml` DSFL or built-in template `workflow` / `state_machine` / `protocol` / `cluster` / `config_policy`; Python DSFLs such as `approval_flow` exit `2`), expands `[exprs.*]` macros and state-level `[properties.*]` macros (`kind` in `"forbid"`, `"assume"`, `"init"` — where `kind = "forbid"` expands to the safety invariant `not (<bad_expr>)`, supporting both expression-style `require_before(paid, approved)` and statement-style `require_before paid approved` / `forbid_flag(paid) when not approved`; macros referencing non-boolean parameters such as `type = "state"` or `state:`-prefixed arguments exit `2`). Note that `prove --equiv` / `--implies --domain` evaluates all free identifiers in expanded macros (such as `require_before(paid, approved)` in `workflow`) as **independent propositional boolean atoms** — ideal for proving algebraic macro identities like `require_before(a, b) <-> (not a or b)` over boolean flags (`flag:a`, `flag:b`), whereas mutually-exclusive `state_machine` state invariants depend on one-hot state constraints verified by `check --domain`.
- **Bool-in-`Nat` Encoding & `NatRec` Synthesis:** Booleans are encoded over `Nat` (`Zero` = `false`, `Succ Zero` = `true`, normalized via `b2n : (-> Nat Nat)`) with canonical prelude definitions (`b2n`, `bnot`, `band`, `bor`, `bimp`, `biff`, `bxor`, `add`, `le_nat`, `add_zero_r`, `add_succ_r`, `bnot_b2n_involutive`). User parameter names colliding with `.xrytt` prelude definitions (`band`, `bor`, `b2n`, etc.) or reserved `.xrytt` tokens are α-renamed cleanly on `Pi`/`Lam` binders so they never shadow the prelude. `--equiv` proves `(Eq Nat lhs_tt rhs_tt)` and `--implies` proves `(Eq Nat (App band lhs_tt rhs_tt) lhs_tt)` universally quantified over `(Pi ((p1 Nat) ...) ...)` by nested `NatRec` case-splits discharging all $2^k$ leaves with `(Refl Nat Zero)` or `(Refl Nat (Succ Zero))`, then certifies the complete standalone `.xrytt` output through `xiryu-tt` (verifying every expected `QED [<name>]` line and `VERIFIED (ALL THEOREMS QED)`).
- **Exit Codes:**
  - `0` (`[xiryu-tt] Result: VERIFIED`, `QED [<name>]`): truth-table valid and `xiryu-tt` certified the synthesized `.xrytt` proof (writes `-o OUT.xrytt` if requested).
  - `1` (`[xiryu-tt] Result: REJECTED`, `Counterexample: p1=..., ...: lhs=..., rhs=...`): formula is not equivalent / implication fails (`-o` is not written).
  - `2` (`[xiryu] ERROR: ...` on stderr): `> 6` free boolean parameters, true formula nesting depth `> 64` (flat associative `and`/`or`/`<->` chains excluded), inline `#` comments or control/newline characters in CLI inputs, chained `==`/`!=` (`a == b == c`), untyped/non-boolean `==`/`!=` operands (`x == y`, unprefixed `state_or_flag` macro arguments without `flag:`, `state`/`enum` comparisons), non-boolean arithmetic/temporal/container/state constructs (`state`, `state:`, `<`, `+`, temporal `eventually`/`always_eventually` macros), invalid CLI flag combinations (`<proof.xrytt>` combined with `--equiv`/`--implies`, or `--domain`/`--name`/`-o` without `--equiv`/`--implies`), or Python DSFL passed to `--domain`.
