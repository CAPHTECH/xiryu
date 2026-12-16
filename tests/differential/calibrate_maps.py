#!/usr/bin/env python3
"""Fault-injection calibration of the map oracle (issue #119; design 7.2 item 5, fault 1 of 8).

Fault: "drop the last key of every map" in the product's expansion. The oracle in this
directory is written without reading the product's expansion code, so this file cannot
inject the fault by text substitution (as calibrate.py does for the old faults). Instead:

  1. Make a temporary copy of the checkout. In that copy, change `parse_map_decl`
     in xiryu-forge-rs/src/xry_parser.rs so the parsed keys lose the last element
     before the cells are constructed. Build the copy's xiryu-forge worker.
  2. Point XIRYU_FORGE at that worker and run this script with
     --compiler xiryu-forge/bmc_compiler.py to expect DETECTED.
  3. With the normal worker and no --compiler, expect CLEAN.

Detection uses two independent paths, both counted:
  * `enum`: product_enum.compare(reference.explore(text), product_enum.explore_product(text))
    on CORPUS (hand-written map specs) plus generated valid map specs;
  * `diff`: harness.classify (full pipeline: CaDiCaL + kernel) on generated map specs.
Needs a product whose Spec has `public_names` (otherwise exit 2 with the reason).
"""
from __future__ import annotations

import argparse
import collections
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gen  # noqa: E402
import harness  # noqa: E402
import product_enum  # noqa: E402
import reference as ref  # noqa: E402

CORPUS = [
    "mode bmc\nsteps 2\nmap st : -1..0 -> idle | busy = idle\n"
    "action go(k in st): st[k] == idle => next.st[k] == busy\nforbid st[-1] == busy and st[0] == busy\n",
    "mode bmc\nsteps 1\nset s : a | b | c = {a}\naction add(k in s): not s[k] => next.s[k]\nforbid s[c]\n",
    "mode bmc\nsteps 1\nmap m : 007 | 7 -> bool = false\naction t: true => next.m[7]\nforbid m[007]\n",
    "mode bmc\nsteps 1\nmap m : a | b -> 0..2 = 0\naction bump: true => not unchanged(m[a])\nforbid m[b] == 1\n",
]


def check(compiler_path: str | None = None, seed: int = 11, count: int = 120, run_pipeline: bool = True) -> dict:
    """Mismatch counts {"enum": n, "diff": n, "skipped": reason | None} for the compiler at
    `compiler_path` (None: the real one)."""
    runner = harness.setup_env(compiler_path)
    comp = runner.compiler
    why = product_enum.unavailable_reason(comp)
    if why is not None:
        return {"enum": 0, "diff": 0, "skipped": why}
    out: dict = collections.Counter()
    texts = list(CORPUS)
    for text, meta in gen.gen_many(seed, count, probes=False, includes=False, maps=True):
        texts.append(text)
    for text in texts:
        try:
            exp = ref.explore(text)
        except ref.SpecError:
            continue
        try:
            diffs = product_enum.compare(exp, product_enum.explore_product(text, comp))
        except Exception as e:  # noqa: BLE001  (a faulty expansion may crash or reject)
            diffs = [f"{type(e).__name__}: {e}"]
        out["enum"] += bool(diffs)
    if run_pipeline:
        for text, meta in gen.gen_many(seed, count, probes=True, includes=False, maps=True):
            cat, _, _ = harness.classify(text, runner, meta["tags"], meta.get("files"))
            out["diff"] += cat.startswith("MISMATCH") or cat.startswith("GEN")
    return {"enum": out["enum"], "diff": out["diff"], "skipped": None}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--compiler", default=None, help="altered copy of bmc_compiler.py (see module docstring)")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--count", type=int, default=120)
    ap.add_argument("--no-pipeline", action="store_true", help="only the explicit-state enumeration comparison")
    args = ap.parse_args(argv)
    r = check(args.compiler, args.seed, args.count, not args.no_pipeline)
    if r["skipped"]:
        print(f"SKIPPED: {r['skipped']}")
        return 2
    total = r["enum"] + r["diff"]
    if args.compiler:
        print(f"{'DETECTED' if total else 'NOT DETECTED'}: enum={r['enum']} diff={r['diff']}")
        return 0 if total else 1
    print(f"{'CLEAN' if not total else 'MISMATCHES'}: enum={r['enum']} diff={r['diff']}")
    return 0 if not total else 1


if __name__ == "__main__":
    sys.exit(main())
