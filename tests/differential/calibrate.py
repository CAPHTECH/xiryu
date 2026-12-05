#!/usr/bin/env python3
"""Calibration: inject known faults into a temporary copy of bmc_compiler.py and
check that the differential runner detects each one. The real compiler is never
modified.

  python3 tests/differential/calibrate.py --count 2000 --seed 3
Exit code 0 iff every fault is detected (>= 1 MISMATCH) and the unmodified
compiler produces no MISMATCH on the same specs.
"""
from __future__ import annotations

import argparse
import collections
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gen  # noqa: E402
import harness  # noqa: E402

COMPILER = HERE.parent.parent / "xiryu-forge" / "bmc_compiler.py"

# name -> (description, [(old, new), ...]); every `old` must occur in the compiler.
FAULTS = {
    "F1-drop-init": (
        "init clauses not emitted",
        [("            clauses.append([lit_id(0, l) for l in clause])", "            pass")],
    ),
    "F2-trans-off-by-one": (
        "transition relation only unrolled for t < steps-1 (last step unconstrained)",
        [("    for t in range(steps):\n        for clause in spec.transitions:",
          "    for t in range(steps - 1):\n        for clause in spec.transitions:")],
    ),
    "F3-imp-polarity": (
        "`A -> B` encoded with un-negated antecedent",
        [("        return tuple(_neg(_parse_lit(tok, decls)) for tok in lhs.split(\" and \")) + tuple(",
          "        return tuple(_parse_lit(tok, decls) for tok in lhs.split(\" and \")) + tuple(")],
    ),
    "F4-drop-loopback": (
        "LTL loop-back equality s_l == s_N not enforced",
        [("            clauses.append([-lv, -vl, vk])\n            clauses.append([-lv, vl, -vk])",
          "            pass")],
    ),
    "F5-rule-off-by-one": (
        "rules not enforced at the last step",
        [("    for t in range(steps + 1):\n        for clause in spec.rules:",
          "    for t in range(steps):\n        for clause in spec.rules:")],
    ),
    "F6-step-no-safe-prefix": (
        "inductive step does not assume the prefix states are safe",
        [("            for t in range(k):\n                clauses.append([-lit_id(t, term) for term in terms])",
          "            pass")],
    ),
    "F7-enum-at-least-one": (
        "enum/int one-hot loses its at-least-one clause",
        [("    clauses = [tuple((True, False, a) for a in atoms)]  # at least one", "    clauses = []")],
    ),
    "F8-base-depth-short": (
        "k-induction base case stops one step short (depths 0..steps-1)",
        [("    for d in range(spec.steps + 1):\n        yield base_name",
          "    for d in range(spec.steps):\n        yield base_name")],
    ),
    "F9-mangled-atom-names": (
        "CNF slots keyed by the string `name__value` again (a==_x and a_==x share a variable)",
        [("    slot = {a: i for i, a in enumerate(spec.atoms)}\n",
          "    slot = {}\n    for i, a in enumerate(spec.atoms):\n"
          "        slot.setdefault(a[0] if a[1] is None else f\"{a[0]}__{a[1]}\", i)\n"),
         ("        vid = (t + 1 if is_next else t) * width + slot[atom] + 1",
          "        vid = (t + 1 if is_next else t) * width + slot[atom[0] if atom[1] is None "
          "else f\"{atom[0]}__{atom[1]}\"] + 1")],
    ),
    "F10-duplicate-enum-value": (
        "duplicate enum members accepted",
        [("                if v in vals[:i]:", "                if False:")],
    ),
    "F11-redeclaration": (
        "a name may be declared twice (also across var/enum/int)",
        [("    if name in decls:\n        raise XrySpecError(", "    if False:\n        raise XrySpecError(")],
    ),
}


def make_faulty(name: str, outdir: Path) -> Path:
    src = COMPILER.read_text()
    for old, new in FAULTS[name][1]:
        if old not in src:
            raise SystemExit(f"{name}: pattern not found in compiler (update calibrate.py): {old!r}")
        src = src.replace(old, new)
    p = outdir / f"bmc_compiler_{name.replace('-', '_')}.py"
    p.write_text(src)
    return p


def run_set(compiler: str | None, seed: int, count: int) -> collections.Counter:
    runner = harness.setup_env(compiler)
    c = collections.Counter()
    for text, meta in gen.gen_many(seed, count):
        cat = harness.classify(text, runner, meta["tags"])[0]
        c[cat] += 1
    return c


def calibrate(seed: int, count: int, faults=None, outdir: Path | None = None) -> dict:
    sys.dont_write_bytecode = True
    results = {}
    tmp = tempfile.TemporaryDirectory(dir=os.environ.get("XIRYU_DIFF_TMP"))
    outdir = outdir or Path(tmp.name)
    try:
        results["baseline"] = run_set(None, seed, count)
        for name in faults or FAULTS:
            results[name] = run_set(str(make_faulty(name, outdir)), seed, count)
    finally:
        harness.setup_env(None)
        tmp.cleanup()
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=3)
    ap.add_argument("--count", type=int, default=2000)
    args = ap.parse_args(argv)
    res = calibrate(args.seed, args.count)
    ok = True
    print(f"seed={args.seed} count={args.count}")
    for name, c in res.items():
        mism = sum(v for k, v in c.items() if k.startswith("MISMATCH"))
        desc = FAULTS[name][0] if name in FAULTS else "unmodified compiler"
        detected = mism > 0
        if name == "baseline":
            ok &= not detected
        else:
            ok &= detected
        kinds = ", ".join(f"{k}={v}" for k, v in sorted(c.items()) if k.startswith("MISMATCH"))
        print(f"  {name:24s} mismatches={mism:5d} {'DETECTED' if detected else 'not detected'}  [{desc}] {kinds}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
