"""Tests for Issue #119 Phase 3 (`.xry` symbolic indexing reads `m[x]`).

Covers:
- Symbolic reads `m[x]`, multi-arg `m[k1, x]` / `m[x, k2]` / `m[x, y]` / `m[x, x]`, and `set` `s[x]`
- Value kinds: `bool`, `enum`, `int` (including arithmetic, comparisons, negation, implication)
- Strict subrange `int` index variables (`dom(x) ⊆ dom(key)`), negative keys, single-value domains, i64 boundaries
- All read positions: `init`, `rule`/`assume`, `trans`, action guards, action effects (`next.out == m[x]`,
  `next.m[a] == m[x]`, `m[x] -> next.ok`), `forbid`, `invariant`, `eventually`, `always_eventually`,
  `fair`/`weak_fair`/`strong_fair`, quantifier bodies (`forall`/`exists`/`count`), and indexed actions
- Exact auto-framing (`next.out == m[x]` frames every cell of `m`; `next.m[a] == m[x]` frees only `m[a]`)
- Full fail-closed rejection matrix (`SPEC ERROR`, exit 2): symbolic writes (`next.m[x]`, `unchanged(m[x])`,
  `havoc(m[x])`), primed indices (`m[next.x]`), arithmetic/compound indices (`m[x + 1]`, `m[-x]`),
  `bool` index, mismatched `enum`, out-of-range `int`, unknown/ambiguous keys, bare map index, CLI exit 2
- Cartesian product cap (`<= 4096`) + `NodeBudget` + `ClauseBudget` DoS guards
- Independent pre-expansion dict-based oracle comparison (design §7.2 items 1 & 2)
- Fault-injection test proving dropping one value from `dom(x)` causes oracle mismatch (design §7.2 item 5)
"""
from __future__ import annotations

import dataclasses
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
for p in (str(TESTS_DIR), str(REPO / "xiryu-forge"), str(TESTS_DIR / "differential")):
    if p not in sys.path:
        sys.path.insert(0, p)

import bmc_compiler as bc  # noqa: E402
import product_enum  # noqa: E402
import reference as ref  # noqa: E402
from helpers import result_line, run_xiryu  # noqa: E402


def parse(text: str, **kw) -> bc.Spec:
    return bc.parse_spec(text, **kw)


def bmc(body: str, steps: int = 2) -> str:
    return f"mode bmc\nsteps {steps}\n{body}"


def run_check(text: str) -> tuple[int, str, str]:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "spec.xry"
        p.write_text(text, encoding="utf-8")
        r = run_xiryu("check", str(p))
        return r.returncode, r.stdout, r.stderr


class SymbolicReadSemanticsTest(unittest.TestCase):
    def test_bool_enum_int_and_set_symbolic_reads(self):
        # Bool map + set membership + enum map + int map with arithmetic
        spec_txt = bmc(
            "enum who = alice | bob\n"
            "int idx 0..2\n"
            "set active : alice | bob = {alice}\n"
            "map role : alice | bob -> guest | admin\n"
            "map score : 0..2 -> 0..5\n"
            "init role[alice] == admin and role[bob] == guest\n"
            "init score[0] == 1 and score[1] == 2 and score[2] == 3\n"
            "init who == alice and idx == 1\n"
            "action step: active[who] and role[who] == admin and score[idx] + 1 <= 4 => "
            "next.who == bob and next.idx == 2\n"
            "forbid not active[who] and role[who] == admin\n"
            "invariant score[idx] >= 1 and score[idx] <= 3\n",
            steps=2,
        )
        rc, out, err = run_check(spec_txt)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("VERIFIED", result_line(out))

        # Violating check when looking up bob's score/role
        viol_txt = spec_txt.replace(
            "forbid not active[who] and role[who] == admin\n",
            "forbid not active[who] and score[idx] == 3\n",
        )
        rc2, out2, err2 = run_check(viol_txt)
        self.assertEqual(rc2, 1, out2 + err2)
        self.assertIn("VIOLATION", result_line(out2))

    def test_multi_arg_symbolic_reads_and_duplicate_index_var(self):
        # m[k1, x], m[x, k2], m[x, y], m[x, x]
        spec_txt = bmc(
            "enum u = a | b\n"
            "int d 0..1\n"
            "rel perm : a | b, 0..1\n"
            "rel diag : 0..1, 0..1\n"
            "init perm[a, 1] and not perm[a, 0] and perm[b, 0] and not perm[b, 1]\n"
            "init diag[0, 0] and diag[1, 1] and not diag[0, 1] and not diag[1, 0]\n"
            "init u == a and d == 1\n"
            "action swap: perm[u, d] and diag[d, d] => next.u == b and next.d == 0\n"
            "invariant perm[u, d] and diag[d, d]\n"
            "forbid perm[a, d] and perm[u, 0] and u == a and d == 1\n",
            steps=2,
        )
        rc, out, err = run_check(spec_txt)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("VERIFIED", result_line(out))

    def test_subrange_int_index_and_negative_and_i64_bounds(self):
        # Strict subrange: map keys -2..3, index x in -1..1 (only enumerates -1, 0, 1!)
        spec_txt = bmc(
            "map arr : -2..3 -> 0..5\n"
            "int x -1..1\n"
            "init arr[-2] == 5 and arr[3] == 5 and arr[-1] == 1 and arr[0] == 2 and arr[1] == 3 and arr[2] == 0\n"
            "action move: true => havoc(x)\n"
            "forbid arr[x] == 5\n",
            steps=2,
        )
        rc, out, err = run_check(spec_txt)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("VERIFIED", result_line(out))

        # Verify the lowered AST for `arr[x] == 5` only has 3 disjuncts (for dom(x) = {-1, 0, 1}),
        # NOT 6 disjuncts (for map keys -2..3).
        sp = parse(spec_txt)
        self.assertEqual(type(sp.forbids[0]).__name__, "OrNode")
        self.assertEqual(len(sp.forbids[0].items), 3)

        # Single-value index variable and i64 boundary endpoints
        hi = 9223372036854775807
        lo = -9223372036854775808
        sp_hi = parse(bmc(
            f"map m : {hi - 1}..{hi} -> bool = false\n"
            f"int x {hi}..{hi}\n"
            "forbid m[x]\n",
            steps=1,
        ))
        self.assertEqual(len(sp_hi.forbids), 1)
        sp_lo = parse(bmc(
            f"map m : {lo}..{lo + 1} -> bool = false\n"
            f"int x {lo}..{lo}\n"
            "forbid m[x]\n",
            steps=1,
        ))
        self.assertEqual(len(sp_lo.forbids), 1)

    def test_exact_framing_for_symbolic_reads_in_effects(self):
        # 1. `next.out == m[x]` frees `out` and frames EVERY cell of `m` (bool, enum, int).
        for label, decls, init_s, eff_s, framed_prop, reach_prop in [
            (
                "bool",
                "enum x = a | b\nmap m : a | b -> bool\nvar out\n",
                "init m[a] and not m[b] and not out and x == a\n",
                "next.out == m[x]",
                "forbid not m[a] or m[b]\n",
                "forbid out\n",
            ),
            (
                "enum",
                "enum x = a | b\nmap m : a | b -> idle | busy\nenum out = idle | busy\n",
                "init m[a] == busy and m[b] == idle and out == idle and x == a\n",
                "next.out == m[x]",
                "forbid m[a] != busy or m[b] != idle\n",
                "forbid out == busy\n",
            ),
            (
                "int",
                "int x 0..1\nmap m : 0..1 -> 0..3\nint out 0..3\n",
                "init m[0] == 2 and m[1] == 1 and out == 0 and x == 0\n",
                "next.out == m[x]",
                "forbid m[0] != 2 or m[1] != 1\n",
                "forbid out == 2\n",
            ),
        ]:
            with self.subTest(kind=label):
                base = bmc(decls + init_s + f"action read: true => {eff_s}\n", steps=2)
                rc_f, out_f, err_f = run_check(base + framed_prop)
                self.assertEqual(rc_f, 0, f"{label} framing violated:\n{out_f}{err_f}")
                rc_r, out_r, err_r = run_check(base + reach_prop)
                self.assertEqual(rc_r, 1, f"{label} effect did not assign out:\n{out_r}{err_r}")

        # 2. Constant write + symbolic read: `next.m[a] == m[x]` frees ONLY `m[a]`, frames `m[b]` & `m[c]`!
        copy_spec = bmc(
            "enum x = a | b | c\n"
            "map m : a | b | c -> 0..3\n"
            "init m[a] == 0 and m[b] == 2 and m[c] == 3 and x == b\n"
            "action copy_to_a: true => next.m[a] == m[x]\n",
            steps=2,
        )
        rc_ok, out_ok, err_ok = run_check(copy_spec + "forbid m[b] != 2 or m[c] != 3\n")
        self.assertEqual(rc_ok, 0, out_ok + err_ok)
        rc_mv, out_mv, err_mv = run_check(copy_spec + "forbid m[a] == 2\n")
        self.assertEqual(rc_mv, 1, out_mv + err_mv)

        # 3. `m[x] -> next.ok` frames all cells of `m` while freeing `ok`.
        imp_spec = bmc(
            "enum x = a | b\n"
            "set m : a | b = {a}\n"
            "var ok\n"
            "init not ok and x == a\n"
            "action check_it: true => m[x] -> next.ok\n",
            steps=2,
        )
        rc_imp_f, out_imp_f, err_imp_f = run_check(imp_spec + "forbid not m[a] or m[b]\n")
        self.assertEqual(rc_imp_f, 0, out_imp_f + err_imp_f)
        rc_imp_v, out_imp_v, err_imp_v = run_check(imp_spec + "forbid ok\n")
        self.assertEqual(rc_imp_v, 1, out_imp_v + err_imp_v)

    def test_quantifiers_indexed_actions_trans_rule_and_ltl_fairness(self):
        # Quantifier + symbolic read (`forall(k in rows: grid[k, col])`, `exists`, `count`)
        q_spec = bmc(
            "set rows : r0 | r1 = {}\n"
            "enum col = c0 | c1\n"
            "rel grid : r0 | r1, c0 | c1\n"
            "init not grid[r0, c0] and grid[r0, c1] and not grid[r1, c0] and grid[r1, c1] and col == c1\n"
            "rule exists(k in rows: grid[k, col])\n"
            "action keep(k in rows): grid[k, col] => unchanged(col)\n"
            "invariant forall(k in rows: grid[k, col]) and count(k in rows: grid[k, col]) == 2\n",
            steps=2,
        )
        rc, out, err = run_check(q_spec)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("VERIFIED", result_line(out))

        # Raw `trans` with symbolic arithmetic & parenthesized int comparison
        t_spec = bmc(
            "int x 0..1\n"
            "int y 0..1\n"
            "map m : 0..1 -> 0..3\n"
            "init m[0] == 1 and m[1] == 2 and x == 0 and y == 1\n"
            "trans unchanged(m) and ((m[x] + 1) <= m[y] -> next.x == 1 and next.y == 0)\n"
            "trans not ((m[x] + 1) <= m[y]) -> unchanged(x, y)\n"
            "forbid m[x] == 2 and m[y] == 1\n",
            steps=2,
        )
        rc_t, out_t, err_t = run_check(t_spec)
        self.assertEqual(rc_t, 1, out_t + err_t)

        # LTL + always_eventually + fair / weak_fair / strong_fair with symbolic reads
        ltl_spec = (
            "mode ltl_complete\n"
            "steps 8\n"
            "enum cur = a | b\n"
            "set ready : a | b = {b}\n"
            "var done\n"
            "init cur == a and not done\n"
            "action advance: not ready[cur] => next.cur == b\n"
            "action finish: ready[cur] => next.done\n"
            "action idle: true => true\n"
            "weak_fair ready[cur] -> next.done\n"
            "strong_fair not ready[cur] -> next.cur == b\n"
            "fair ready[cur] or not ready[cur]\n"
            "always_eventually not ready[cur] -> done\n"
            "eventually done\n"
        )
        rc_l, out_l, err_l = run_check(ltl_spec)
        self.assertEqual(rc_l, 0, out_l + err_l)
        self.assertIn("VERIFIED", result_line(out_l))


class SymbolicReadRejectionMatrixTest(unittest.TestCase):
    def test_full_rejection_matrix(self):
        base = (
            "enum e = a | b\n"
            "enum e_rev = b | a\n"
            "enum e_sub = a\n"
            "enum e_other = a | c\n"
            "int i_ok 0..2\n"
            "int i_lo -1..1\n"
            "int i_hi 1..3\n"
            "var flag\n"
            "map ml : a | b -> bool = false\n"
            "map mi : 0..2 -> 0..3 = 0\n"
            "map me : a | b -> idle | busy = idle\n"
            "rel r2 : a | b, 0..2 = false\n"
            "map other_m : a | b -> bool = false\n"
        )
        cases = {
            # Symbolic writes rejected (reads-first per Q3)
            "action w: true => next.ml[e]\nforbid false\n": "Symbolic write 'next.ml\\[e\\]' is not supported",
            "action w: true => next.mi[i_ok] == 1\nforbid false\n": "Symbolic write 'next.mi\\[i_ok\\]' is not supported",
            "action w: true => next.r2[a, i_ok]\nforbid false\n": "Symbolic write 'next.r2\\[a,i_ok\\]' is not supported",
            "action w: true => next.r2[e, i_ok]\nforbid false\n": "Symbolic write 'next.r2\\[e,i_ok\\]' is not supported",
            "action w: true => unchanged(ml[e])\nforbid false\n": "Symbolic index 'ml\\[e\\]' is not allowed in `unchanged\\(...\\)`",
            "action w: true => havoc(ml[e])\nforbid false\n": "Symbolic index 'ml\\[e\\]' is not allowed in `havoc\\(...\\)`",
            "action w: true => unchanged(mi[i_ok])\nforbid false\n": "Symbolic index 'mi\\[i_ok\\]' is not allowed in `unchanged\\(...\\)`",
            "action w: true => havoc(r2[e, 0])\nforbid false\n": "Symbolic index 'r2\\[e,0\\]' is not allowed in `havoc\\(...\\)`",
            # Primed index rejected
            "action w: true => ml[next.e]\nforbid false\n": "Invalid map key",
            "action w: true => mi[next.i_ok] == 0\nforbid false\n": "Invalid map key",
            "action w: true => r2[a, next.i_ok]\nforbid false\n": "Invalid map key",
            # Arithmetic / compound / unary sign index rejected
            "forbid mi[i_ok + 1] == 0\n": "Invalid map key",
            "forbid mi[i_ok - 1] == 0\n": "Invalid map key",
            "forbid mi[-i_ok] == 0\n": "Arithmetic or unary sign in symbolic key",
            "forbid mi[+i_ok] == 0\n": "Arithmetic or unary sign in symbolic key",
            "forbid ml[-e]\n": "Arithmetic or unary sign in symbolic key",
            # Wrong variable kind as index
            "forbid ml[flag]\n": "is a `bool` variable",
            "forbid mi[flag] == 0\n": "is a `bool` variable",
            "forbid ml[i_ok]\n": "is a `int` variable",
            "forbid mi[e] == 0\n": "is a `enum` variable",
            "forbid ml[other_m]\n": "cannot be used as a symbolic index",
            "forbid mi[other_m] == 0\n": "cannot be used as a symbolic index",
            # Mismatched enum domains (order, subset, different labels)
            "forbid ml[e_rev]\n": "do not match map 'ml' key domain",
            "forbid ml[e_sub]\n": "do not match map 'ml' key domain",
            "forbid ml[e_other]\n": "do not match map 'ml' key domain",
            # Out-of-range int index domains
            "forbid mi[i_lo] == 0\n": "out of range for map 'mi'",
            "forbid mi[i_hi] == 0\n": "out of range for map 'mi'",
            # Unbound / unknown variable
            "forbid ml[unknown]\n": "is not a key of map 'ml'",
            "forbid mi[unknown] == 0\n": "is not an integer key of map 'mi'",
            # Ambiguous key: declared enum variable whose name is ALSO a key label of the map
            "enum a = a | b\nforbid ml[a]\n": "Ambiguous key 'a'",
            # Value-type / comparison errors with symbolic reads (must never leak `@s0`)
            "forbid mi[i_ok] == 9\n": "Out-of-range integer comparison 'mi\\[i_ok\\]==9'",
            "forbid 9 == mi[i_ok]\n": "Out-of-range integer comparison '9==mi\\[i_ok\\]'",
            "forbid mi[i_ok]\n": "'mi\\[i_ok\\]' is an enum/int",
            "forbid me[e]\n": "'me\\[e\\]' is an enum/int",
            "forbid ml[e] < ml[e]\n": "Ordered comparison `<` is only supported on `int`",
            "forbid me[e] <= me[e]\n": "Ordered comparison `<=` is only supported on `int`",
            "forbid ml[e] == me[e]\n": "Cannot compare boolean `var`",
            "forbid flag == me[e]\n": "Cannot compare boolean `var`",
            "forbid ml == ml[e]\n": "Cannot compare map 'ml' with 'ml\\[e\\]'",
            "forbid ml[e] == other_m\n": "Map 'other_m' needs a key here",
            "forbid mi[i_ok] == e\n": "Arithmetic/ordered comparison is only supported on `int`",
            "forbid mi[i_ok] == bogus_val\n": "Unknown value or unsupported comparison in 'mi\\[i_ok\\]==bogus_val'",
        }
        for body, pat in cases.items():
            with self.subTest(body=body):
                with self.assertRaisesRegex(bc.XrySpecError, pat) as cm:
                    parse(bmc(base + body))
                self.assertNotIn("@s", str(cm.exception), f"internal placeholder leaked: {cm.exception}")

    def test_cli_exit_2_and_fair_and_refine_lhs_and_conserve_reject_symbolic(self):
        # CLI exit 2 on symbolic write
        rc, out, err = run_check(bmc("int x 0..1\nmap m : 0..1 -> bool\naction w: true => next.m[x]\nforbid false\n"))
        self.assertEqual(rc, 2, out + err)
        self.assertIn("[xiryu] SPEC ERROR:", err)
        self.assertNotIn("@s", err)

        # Fairness `fair act(x)` with symbolic variable rejected
        ltl_bad = (
            "mode ltl\nsteps 2\nint x 0..1\nmap m : 0..1 -> bool = false\n"
            "action set(k in m): true => next.m[k]\nfair set(x)\neventually m[0]\n"
        )
        with self.assertRaises(bc.XrySpecError):
            parse(ltl_bad)

        # `structure --conserve "m[x]"` and `refine` LHS `m[x] := ...` fail closed (exit 2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sp = root / "s.xry"
            sp.write_text(
                bmc("int x 0..1\nmap m : 0..1 -> 0..2 = 0\naction idle: true => true\nforbid false\n"),
                encoding="utf-8",
            )
            st = run_xiryu("structure", str(sp), "--checks", "none", "--conserve", "m[x]")
            self.assertEqual(st.returncode, 2, st.stdout + st.stderr)
            self.assertIn("Symbolic key 'x'", st.stderr)

            mp = root / "map.txt"
            mp.write_text("m[x] := m[0]\n", encoding="utf-8")
            rf = run_xiryu("refine", str(sp), str(sp), str(mp))
            self.assertEqual(rf.returncode, 2, rf.stdout + rf.stderr)
            self.assertIn("Symbolic key 'x'", rf.stderr)


class SymbolicBudgetAndDosTest(unittest.TestCase):
    def test_cartesian_product_cap_prevents_dos_before_allocation(self):
        # 17 * 17 * 17 = 4913 > 4096: rejected immediately before allocating expanded disjunction!
        dos_3var = bmc(
            "int x 0..16\n"
            "int y 0..16\n"
            "int z 0..16\n"
            "map m : 0..16 -> 0..2 = 0\n"
            "forbid m[x] + m[y] + m[z] == 0\n",
            steps=1,
        )
        with self.assertRaisesRegex(bc.XrySpecError, "spans more than 4096 index combinations"):
            parse(dos_3var)

        # Multi-arg 65 * 65 = 4225 > 4096: rejected immediately!
        dos_2arg = bmc(
            "int x 0..64\n"
            "int y 0..64\n"
            "rel g : 0..64, 0..64 = false\n"
            "forbid g[x, y]\n",
            steps=1,
        )
        with self.assertRaisesRegex(bc.XrySpecError, "spans more than 4096 index combinations"):
            parse(dos_2arg)

        # Two bool maps compared symbolically: 65 * 64 = 4160 > 4096 -> rejected!
        dos_eq = bmc(
            "int x 0..64\n"
            "int y 0..63\n"
            "map a : 0..64 -> bool = false\n"
            "map b : 0..63 -> bool = false\n"
            "forbid a[x] == b[y]\n",
            steps=1,
        )
        with self.assertRaisesRegex(bc.XrySpecError, "spans more than 4096 index combinations"):
            parse(dos_eq)

        # Same variable repeated (`m[x] + m[x] + m[x] == 0`) has product |dom(x)| = 17 <= 4096 -> accepted!
        same_var_ok = bmc(
            "int x 0..16\n"
            "map m : 0..16 -> 0..2 = 0\n"
            "forbid m[x] + m[x] + m[x] == 0\n",
            steps=1,
        )
        sp = parse(same_var_ok)
        self.assertEqual(len(sp.forbids), 1)

    def test_clause_budget_accounts_for_expanded_symbolic_ast(self):
        # 64 * 64 = 4096 combinations (within Cartesian cap), each comparing 2 int cells with 10 values
        # (`m[x] == n[y]` in `trans` -> ~4096 * 33 = ~135k clauses per line; 2 lines exceed 250,000!).
        # ClauseBudget MUST catch this in `B=` rather than letting it slip through!
        over_budget = bmc(
            "int x 0..63\n"
            "int y 0..63\n"
            "map m : 0..63 -> 0..9 = 0\n"
            "map n : 0..63 -> 0..9 = 0\n"
            "trans m[x] == n[y]\n"
            "trans m[x] != n[y]\n"
            "forbid false\n",
            steps=1,
        )
        with self.assertRaisesRegex(bc.XrySpecError, "more than 250000 CNF clauses per transition"):
            parse(over_budget)


class IndependentOracleAndFaultInjectionPhase3Test(unittest.TestCase):
    """Design §7.2 items 1, 2 & 5: compare unexpanded dict-lookup `reference.explore`
    against the Rust product's lowered `Spec` (`product_enum.explore_product`), plus
    fault injection proving dropping one value from `dom(x)` causes oracle mismatch."""

    ORACLE_SPECS = [
        (
            "bool_map_label_sym_read_and_framing",
            "mode bmc\nsteps 2\n"
            "enum who = a | b\n"
            "map flag : a | b -> bool\n"
            "var out\n"
            "init flag[a] and not flag[b] and not out and who == a\n"
            "action copy: true => next.out == flag[who]\n"
            "action switch: true => next.who == b\n"
            "forbid out and flag[b]\n",
        ),
        (
            "set_membership_sym_read_and_imp_effect",
            "mode bmc\nsteps 2\n"
            "enum who = a | b\n"
            "set mem : a | b = {a}\n"
            "var ok\n"
            "init not ok\n"
            "action check: true => mem[who] -> next.ok\n"
            "action flip: true => next.who != who\n"
            "invariant not (mem[who] and not ok) or not ok\n",
        ),
        (
            "enum_map_sym_read_and_const_write",
            "mode bmc\nsteps 2\n"
            "enum x = a | b\n"
            "map st : a | b -> idle | busy\n"
            "init st[a] == idle and st[b] == busy\n"
            "action cp: true => next.st[a] == st[x]\n"
            "action mv: true => next.x == b\n"
            "forbid st[a] == busy and st[b] == idle\n",
        ),
        (
            "int_map_subrange_arith_and_comparison",
            "mode bmc\nsteps 2\n"
            "int x -1..0\n"
            "map cnt : -1..1 -> 0..2\n"
            "int out 0..2\n"
            "init cnt[-1] == 1 and cnt[0] == 2 and cnt[1] == 0 and out == 0\n"
            "action load: cnt[x] + 1 <= 3 => next.out == cnt[x]\n"
            "action incx: x < 0 => next.x == x + 1\n"
            "forbid out == 2 and x == -1\n",
        ),
        (
            "multi_arg_mixed_and_double_sym_and_diag",
            "mode bmc\nsteps 2\n"
            "enum r = a | b\n"
            "int c 0..1\n"
            "rel g : a | b, 0..1\n"
            "init not g[a, 0] and g[a, 1] and g[b, 0] and not g[b, 1]\n"
            "action step: g[r, c] => next.c == 1 - c\n"
            "action flip_r: true => next.r != r\n"
            "forbid g[a, c] and g[r, 0] and not g[r, c]\n",
        ),
        (
            "quantifier_and_indexed_action_with_sym_read",
            "mode bmc\nsteps 2\n"
            "set rows : r0 | r1 = {}\n"
            "int col 0..1\n"
            "rel grid : r0 | r1, 0..1\n"
            "init not grid[r0, 0] and grid[r0, 1] and not grid[r1, 0] and not grid[r1, 1] and col == 1\n"
            "action flip_col: exists(k in rows: grid[k, col]) => next.col == 1 - col\n"
            "action touch(k in rows): grid[k, col] => next.rows[k]\n"
            "invariant count(k in rows: grid[k, col]) <= 1\n",
        ),
        (
            "ltl_complete_with_sym_fairness_and_always_eventually",
            "mode ltl_complete\nsteps 3\n"
            "enum cur = a | b\n"
            "set ready : a | b = {b}\n"
            "var done\n"
            "init cur == a and not done\n"
            "action go: not ready[cur] => next.cur == b\n"
            "action fin: ready[cur] => next.done\n"
            "action idle: true => true\n"
            "weak_fair ready[cur] -> next.done\n"
            "strong_fair not ready[cur] -> next.cur == b\n"
            "always_eventually not ready[cur] -> done\n",
        ),
    ]

    def test_oracle_matches_product_expansion(self):
        for label, spec_txt in self.ORACLE_SPECS:
            with self.subTest(spec=label):
                expected = ref.explore(spec_txt)
                self.assertFalse(expected.verdicts["vacuous"], f"{label} is unexpectedly vacuous")
                actual = product_enum.explore_product(spec_txt, bc)
                diffs = product_enum.compare(expected, actual)
                self.assertEqual(diffs, [], f"{label}: {diffs}")

    def test_fault_injection_dropping_one_value_from_dom_x_causes_oracle_mismatch(self):
        # Design §7.2 item 5: dropping the last value (`c`) from `dom(x)` in the expanded
        # disjunction for `forbid m[x]` MUST be caught by the unexpanded dict oracle!
        spec_txt = (
            "mode bmc\nsteps 1\n"
            "enum x = a | b | c\n"
            "map m : a | b | c -> bool\n"
            "init not m[a] and not m[b] and m[c] and x == c\n"
            "action stay: true => true\n"
            "forbid m[x]\n"
        )
        expected = ref.explore(spec_txt)
        actual_ok = product_enum.explore_product(spec_txt, bc)
        self.assertEqual(product_enum.compare(expected, actual_ok), [])
        self.assertTrue(expected.verdicts["bmc_prefix"])  # violation at step 0 (x=c, m[c]=true)

        # Inject fault: drop the last disjunct (the `x == c` branch) from the product's lowered `forbid`.
        psp = bc.parse_spec(spec_txt)
        forbid_ast = psp.forbids[0]
        self.assertEqual(type(forbid_ast).__name__, "OrNode")
        self.assertEqual(len(forbid_ast.items), 3)
        faulty_forbid = bc.OrNode(items=forbid_ast.items[:-1])
        faulty_psp = dataclasses.replace(psp, forbids=[faulty_forbid])

        pn = dict(faulty_psp.public_names)
        model = product_enum.product_model(faulty_psp)
        kinds = {d.name: d.kind for d in faulty_psp.decls}

        def pub_state(i):
            s = model.states[i]
            return ref.freeze({pn.get(nm, nm): (bool(v) if kinds[nm] == "bool" else v) for nm, v in s.items()})

        faulty_actual = ref.explore_model(model, pub_state, lambda lbl: lbl, "full")
        diffs = product_enum.compare(expected, faulty_actual)
        self.assertTrue(diffs, "oracle failed to catch dropped dom(x) branch!")
        self.assertFalse(faulty_actual.verdicts["bmc_prefix"])  # fault silently hid the violation!


if __name__ == "__main__":
    unittest.main()
