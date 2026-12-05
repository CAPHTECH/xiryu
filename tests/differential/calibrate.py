#!/usr/bin/env python3
"""Calibration: inject known faults into a temporary copy of bmc_compiler.py and
check that the differential runner detects each one. The real compiler is never
modified.

  python3 tests/differential/calibrate.py --count 2000 --seed 3
Exit code 0 iff every fault is detected (>= 1 MISMATCH) and the unmodified
compiler produces no MISMATCH on the same specs.

The corpus is the `count` generated specs (gen.spec_at(seed, i), single- and multi-file)
plus the fixed targeted LTL specs of targeted.py at steps 1..13; the output splits each
fault's mismatches into `gen=` and `targeted=`.
"""
from __future__ import annotations

import argparse
import collections
import multiprocessing as mp
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gen  # noqa: E402
import harness  # noqa: E402
import targeted  # noqa: E402

_TARGETED = targeted.instances()

COMPILER = HERE.parent.parent / "xiryu-forge" / "bmc_compiler.py"

# name -> (description, [(old, new), ...]); every `old` must occur in the compiler.
FAULTS = {
    "F1-drop-init": (
        "init clauses not emitted",
        [("        for expr in spec.inits:\n            emitter.emit_implies([], _to_nnf(expr), 0)",
          "        pass")],
    ),
    "F2-trans-off-by-one": (
        "transition relation only unrolled for t < steps-1 (last step unconstrained)",
        [("    for t in range(steps):\n        for expr in spec.transitions:",
          "    for t in range(max(0, steps - 1)):\n        for expr in spec.transitions:")],
    ),
    "F3-imp-polarity": (
        "`A -> B` encoded with un-negated antecedent",
        [("            return _make_or((_to_nnf(node.lhs, True), _to_nnf(node.rhs, False)))",
          "            return _make_or((_to_nnf(node.lhs, False), _to_nnf(node.rhs, False)))")],
    ),
    "F4-drop-loopback": (
        "LTL loop-back equality s_l == s_N not enforced",
        [("            clauses.append([-lv, -vl, vk])\n            clauses.append([-lv, vl, -vk])",
          "            pass")],
    ),
    "F5-rule-off-by-one": (
        "rules not enforced at the last step",
        [("    for t in range(steps + 1):\n        for expr in spec.rules:",
          "    for t in range(steps):\n        for expr in spec.rules:")],
    ),
    "F6-step-no-safe-prefix": (
        "inductive step does not assume the prefix states are safe",
        [("            for t in range(k):\n                emitter.emit_implies([], neg_forbid, t)",
          "            pass")],
    ),
    "F7-enum-at-least-one": (
        "enum/int one-hot loses its at-least-one clause",
        [("    clauses = [OrNode(tuple(LitNode(True, False, a) for a in atoms))]", "    clauses = []")],
    ),
    "F8-base-depth-short": (
        "k-induction base case stops one step short (depths 0..steps-1)",
        [("    for d in range(spec.steps + 1):\n        yield base_name",
          "    for d in range(spec.steps):\n        yield base_name")],
    ),
    "F9-mangled-atom-names": (
        "CNF slots keyed by the string `name__value` again (a==_x and a_==x share a variable)",
        [("    slot = {a: i for i, a in enumerate(spec.atoms)}\n\n    def lit_id",
          "    slot = {}\n    for i, a in enumerate(spec.atoms):\n"
          "        slot.setdefault(a[0] if a[1] is None else f\"{a[0]}__{a[1]}\", i)\n\n    def lit_id"),
         ("        vid = (t + 1 if lit.is_next else t) * width + slot[lit.atom] + 1",
          "        vid = (t + 1 if lit.is_next else t) * width + slot[lit.atom[0] if lit.atom[1] is None "
          "else f\"{lit.atom[0]}__{lit.atom[1]}\"] + 1")],
    ),
    "F10-duplicate-enum-value": (
        "duplicate enum members accepted",
        [("                if v in vals[:i]:", "                if False:")],
    ),
    "F11-redeclaration": (
        "a name may be declared twice (also across var/enum/int)",
        [("    if name in decls:\n        raise _spec_error(", "    if False:\n        raise _spec_error(")],
    ),
    "F12-drop-frame-condition": (
        "automatic frame conditions omitted for unmodified vars in action",
        [("        if frame_vars:\n            frame_ast = _make_unchanged(list(frame_vars), decls)\n"
          "            eff_ast = AndNode((eff_ast, frame_ast))",
          "        if False:\n            pass")],
    ),
    "F13-drop-fairness": (
        "justice and compassion constraints omitted in LTL lasso",
        [("        clauses.append(j_sats)", "        pass"),
         ("        clauses.append([no_e, *t_sats])", "        pass")],
    ),
    "F14-drop-product-bits": (
        "completeness check omits product monitor/fairness bits from vertex distinctness",
        [("        return s_bools + extra_bools[t], s_onehots + extra_onehots[t]",
          "        return s_bools, s_onehots")],
    ),
    # The fair-run (non-vacuity) phase is driven by runner.verify_text, which calibration
    # does not copy; its CNF comes from the compiler. Returning the init+rule CNF (already
    # known SAT) makes the phase pass unconditionally, the same observable behaviour as a
    # runner that skips it.
    "F15-drop-fair-run": (
        "fair-run check degenerates to the sanity check (no VACUOUS for runs without a fair lasso)",
        [("    return _build_ltl_lasso_cnf(spec, with_property=False)", "    return sanity_cnf(spec)")],
    ),
    "F16-splitlines": (
        "spec lines split with str.splitlines (\\v, \\f, U+2028, ... become line breaks)",
        [('    lines = text.split("\\n")', "    lines = text.splitlines()")],
    ),
    "F17-reserved-enum-value": (
        "reserved words accepted as enum values",
        [("                if v in RESERVED:\n                    raise _spec_error(\n"
          "                        f\"{v!r} is a reserved word and cannot be an enum value",
          "                if False:\n                    raise _spec_error(\n"
          "                        f\"{v!r} is a reserved word and cannot be an enum value")],
    ),
    # Encoder faults from the independent encoder review (T1-T13 of its fault list).
    "T1-iff-negated-ignored": (
        "negated compound `<->` encoded as the positive biconditional",
        [("            if not nnf_node.negated:\n", "            if True:\n")],
    ),
    "T2-tseitin-one-sided": (
        "Tseitin variable of a compound `<->` side only implies the subformula (z -> ast)",
        [("        self.emit_implies([z], _to_nnf(ast, True), t)\n", "")],
    ),
    "T3-or-compound-sign": (
        "selector of a compound `or` branch emitted with the wrong sign",
        [("                self.emit_implies([-z], comp, t)\n", "                self.emit_implies([z], comp, t)\n")],
    ),
    "T6-and-or-swapped": (
        "`or` binds tighter than `and`",
        [("        return items[0] if len(items) == 1 else OrNode(tuple(items))\n\n    def parse_conj",
          "        return items[0] if len(items) == 1 else AndNode(tuple(items))\n\n    def parse_conj"),
         ("        while self.peek() == \"or\":", "        while self.peek() == \"and\":"),
         ("        while self.peek() == \"and\":\n            self.take()\n            items.append(self.parse_unary())\n"
          "        return items[0] if len(items) == 1 else AndNode(tuple(items))",
          "        while self.peek() == \"or\":\n            self.take()\n            items.append(self.parse_unary())\n"
          "        return items[0] if len(items) == 1 else OrNode(tuple(items))")],
    ),
    "T7-imp-left-assoc": (
        "`->` parsed left-associative",
        [("            rhs = self.parse_imp()\n            return ImpNode(lhs, rhs)",
          "            rhs = self.parse_disj()\n            node = ImpNode(lhs, rhs)\n"
          "            while self.peek() == '->':\n                self.take()\n"
          "                node = ImpNode(node, self.parse_disj())\n            return node")],
    ),
    "T13-iff-neg-simple-wrong": (
        "wrong NNF for a negated `<->` of two literals",
        [("            return _make_and((_make_or((a_pos, b_pos)), _make_or((a_neg, b_neg))))",
          "            return _make_or((_make_and((a_pos, b_pos)), _make_and((a_neg, b_neg))))")],
    ),
    "F18-arith-wrong-op": (
        "integer addition `+` evaluated as subtraction `-`",
        [("        return lv + rv if expr.op == \"+\" else lv - rv",
          "        return lv - rv if expr.op == \"+\" else lv + rv")],
    ),
    # Bounded-int lowering faults (G1, G2, G3, G6 of the integer-arithmetic review).
    "A1-fast-eq-out-of-range-ignored": (
        "`v == f(u)` shortcut: a value of u whose result leaves v's range is not excluded",
        [("                    else:\n"
          "                        clauses.append(LitNode(False, other_var[0], (other_var[1], ov)))",
          "                    else:\n"
          "                        pass")],
    ),
    "A2-general-unsat-combo-skipped": (
        "general multi-variable lowering: combinations with no satisfying value are not excluded",
        [("        if isinstance(conseq, BoolConst) and not conseq.value:\n            if len(ant_lits) == 1:",
          "        if isinstance(conseq, BoolConst) and not conseq.value:\n            continue\n"
          "            if len(ant_lits) == 1:")],
    ),
    "A3-arith-next-not-modified": (
        "`next.v` inside an integer comparison does not exclude v from the action's automatic frame",
        [("        if is_next:\n            self.next_vars.add(name)\n        return IntVar(is_next, name)",
          "        return IntVar(is_next, name)")],
    ),
    "A6-fast-ne-as-eq": (
        "`v != f(u)` shortcut encodes `v == f(u)`",
        [("                        clauses.append(ImpNode(ant, LitNode(False, target_var[0], (target_var[1], tv))))",
          "                        clauses.append(ImpNode(ant, LitNode(True, target_var[0], (target_var[1], tv))))")],
    ),
    # `include` expansion faults.
    "I1-included-rules-dropped": (
        "`rule` lines of included files are ignored",
        [("                    out.extend(walk_text(inc_text, target.parent, display_name(target)))",
          "                    out.extend(sl for sl in walk_text(inc_text, target.parent, display_name(target))\n"
          "                               if not sl.text.strip().startswith(\"rule \"))")],
    ),
    "I2-diamond-not-deduplicated": (
        "a file included again after it was expanded is expanded twice (no diamond deduplication)",
        [("                if target in seen_done:\n                    continue",
          "                if False:\n                    continue")],
    ),
    "I3-include-relative-to-root": (
        "nested `include` resolved relative to the top-level spec instead of the including file",
        [("                target = (cur_dir / arg).resolve()",
          "                target = ((root_base or cur_dir) / arg).resolve()")],
    ),
    # LTL "too strong" faults (the encoding excludes real counterexamples or real product
    # paths -> false VERIFIED), from the LTL encoder review.
    "L1-distinct-drop-ph": (
        "ltl_complete simple-path distinctness ignores the fairness-phase tracker `ph`",
        [("        return s_bools + extra_bools[t], s_onehots + extra_onehots[t]",
          "        return s_bools + extra_bools[t], s_onehots")],
    ),
    "L2-justice-at-loop-start": (
        "a justice constraint may only be satisfied at the loop start (not anywhere in the loop)",
        [("            clauses.append([-jv, in_loop[t]])\n",
          "            clauses.append([-jv, loop_vars[t]])\n")],
    ),
    "L3-ae-goal-false-from-0": (
        "always_eventually: the goal must be false from step 0 (not from the loop start) on the loop",
        [("            clauses.append([-ngf_loop, -loop_vars[l], ngf[l]])",
          "            clauses.append([-ngf_loop, -loop_vars[l], ngf[0]])")],
    ),
    "L4-ae-drop-bv-cyc": (
        "always_eventually: the in-loop trigger counterexample (bv_cyc) is not a bad case",
        [("            bad_vars.append(bv_cyc)\n", "")],
    ),
}


def make_faulty(name: str, outdir: Path) -> Path:
    src = COMPILER.read_text()
    for old, new in FAULTS[name][1]:
        if src.count(old) != 1:
            raise SystemExit(f"{name}: pattern occurs {src.count(old)} times in the compiler, "
                             f"expected exactly once (update calibrate.py): {old!r}")
        src = src.replace(old, new)
    p = outdir / f"bmc_compiler_{name.replace('-', '_')}.py"
    p.write_text(src)
    return p


_CURRENT: list = [object(), None]  # (compiler path, runner) installed in this process


def _init_worker():
    sys.dont_write_bytecode = True


def _classify_one(item) -> tuple[int | str, str]:
    """index (int: generated spec, str: targeted.py instance) -> category."""
    compiler, seed, index = item
    if _CURRENT[0] != compiler:  # harness.setup_env swaps runner.compiler process-wide
        _CURRENT[:] = [compiler, harness.setup_env(compiler)]
    if isinstance(index, str):
        return index, harness.classify(_TARGETED[index], _CURRENT[1], ())[0]
    text, meta = gen.spec_at(seed, index)
    return index, harness.classify(text, _CURRENT[1], meta["tags"], meta.get("files"))[0]


def _bad(cat: str) -> bool:
    return cat.startswith(("MISMATCH", "GEN"))


def run_set(compiler: str | None, seed: int, count: int, pool=None) -> dict[int | str, str]:
    """index -> category for generated specs 0 .. count-1 and the targeted instances."""
    items = [(compiler, seed, i) for i in range(count)] + [(compiler, seed, k) for k in _TARGETED]
    it = map(_classify_one, items) if pool is None else pool.imap_unordered(_classify_one, items, chunksize=8)
    return dict(it)


def calibrate(seed: int, count: int, faults=None, outdir: Path | None = None,
              workers: int | None = None) -> dict:
    sys.dont_write_bytecode = True
    results = {}
    tmp = tempfile.TemporaryDirectory(dir=os.environ.get("XIRYU_DIFF_TMP"))
    outdir = outdir or Path(tmp.name)
    workers = workers if workers is not None else min(16, mp.cpu_count())
    pool = mp.Pool(workers, initializer=_init_worker) if workers > 1 else None
    try:
        base = run_set(None, seed, count, pool)
        results["baseline"] = collections.Counter(base.values())
        # A spec on which the unmodified compiler already mismatches says nothing about a
        # fault: it is excluded from the fault's counts (reported as EXCLUDED-baseline).
        for name in faults or FAULTS:
            got = run_set(str(make_faulty(name, outdir)), seed, count, pool)
            results[name] = collections.Counter(
                "EXCLUDED-baseline" if _bad(base[i]) else cat for i, cat in got.items())
            results.setdefault("_targeted", {})[name] = sum(
                1 for i, cat in got.items() if isinstance(i, str) and cat.startswith("MISMATCH") and not _bad(base[i]))
    finally:
        if pool is not None:
            pool.close()
            pool.join()
        harness.setup_env(None)
        _CURRENT[:] = [object(), None]
        tmp.cleanup()
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=3)
    ap.add_argument("--count", type=int, default=2000)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--fault", action="append", default=None, help="run only these faults")
    args = ap.parse_args(argv)
    t0 = time.time()
    res = calibrate(args.seed, args.count, faults=args.fault, workers=args.workers)
    ok = True
    print(f"seed={args.seed} count={args.count} runtime={time.time() - t0:.1f}s")
    for name, c in res.items():
        if name.startswith("_"):
            continue
        mism = sum(v for k, v in c.items() if k.startswith("MISMATCH"))
        desc = FAULTS[name][0] if name in FAULTS else "unmodified compiler"
        detected = mism > 0
        if name == "baseline":
            gen_bad = sum(v for k, v in c.items() if k.startswith("GEN"))
            ok &= not detected and not gen_bad
            mism += gen_bad
        else:
            ok &= detected
        kinds = ", ".join(f"{k}={v}" for k, v in sorted(c.items()) if k.startswith(("MISMATCH", "GEN")))
        tgt = res.get("_targeted", {}).get(name)
        split = f" (gen={mism - tgt} targeted={tgt})" if tgt is not None else ""
        print(f"  {name:26s} mismatches={mism:5d}{split} {'DETECTED' if detected else 'not detected'}  [{desc}] {kinds}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
