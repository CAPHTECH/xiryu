#!/usr/bin/env python3
"""Big differential run: random specs, pipeline vs reference.

  python3 tests/differential/run_diff.py --count 2000 --seed 1
  python3 tests/differential/run_diff.py --compiler /path/to/faulty_bmc_compiler.py --count 300
  python3 tests/differential/run_diff.py --maps --count 500      # finite maps / sets (issue #119)

Exit code 0 iff no MISMATCH-* category occurred. CaDiCaL is selected like the product:
XIRYU_CADICAL, then `cadical` on PATH.
"""
from __future__ import annotations

import argparse
import collections
import json
import multiprocessing as mp
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen  # noqa: E402
import harness  # noqa: E402
import reference as ref  # noqa: E402

_RUNNER = None


def _init(compiler):
    global _RUNNER
    sys.dont_write_bytecode = True
    _RUNNER = harness.setup_env(compiler)


def status_label(res) -> str:
    if res is None:
        return "rejected"
    if res.phase in ("inductive_step", "sanity", "fair_run"):
        return f"{res.status}@{res.phase}"
    return res.status


def _work(item):
    seed, index, probes, mode, maps = item
    text, meta = gen.spec_at(seed, index, probes, mode, maps=maps)
    cat, why, res = harness.classify(text, _RUNNER, meta["tags"], meta.get("files"))
    return meta, cat, why, text, status_label(res)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--workers", type=int, default=min(16, mp.cpu_count()))
    ap.add_argument("--compiler", default=None, help="alternative bmc_compiler.py (calibration)")
    ap.add_argument("--no-probes", action="store_true")
    ap.add_argument("--maps", action="store_true", help="generate specs with maps / sets (issue #119)")
    ap.add_argument("--mode", choices=gen.MODES, default=None, help="generate only this mode")
    ap.add_argument("--save-repros", action="store_true", help="shrink and save repros")
    ap.add_argument("--max-shrink", type=int, default=3, help="repros saved per category")
    ap.add_argument("--spec", default=None, help="differential-check a single .xry file against reference.py")
    ap.add_argument("--json", default=None)
    args = ap.parse_args(argv)

    if args.spec:
        spec_path = Path(args.spec)
        text = spec_path.read_text(encoding="utf-8")
        runner = harness.setup_env(args.compiler)
        spec = ref.parse_spec(text, base_dir=spec_path.parent, source_name=spec_path.name)
        rv = ref.verdicts(spec)
        res = runner.run_pipeline(spec_path)
        res = harness.to_public(runner, spec, res, text, spec_path.parent)
        cat, why = harness._judge(spec, rv, res)
        print(f"spec={args.spec} category={cat} pipeline={status_label(res)} detail={why}")
        return 1 if cat.startswith("MISMATCH") or cat.startswith("GEN") else 0

    t0 = time.time()
    # specs are generated in the workers (gen.spec_at draws spec i from its own RNG)
    items = [(args.seed, i, not args.no_probes, args.mode, args.maps) for i in range(args.count)]
    by_mode = collections.defaultdict(collections.Counter)
    examples = collections.defaultdict(list)
    statuses = collections.defaultdict(collections.Counter)
    by_tag = collections.defaultdict(collections.Counter)
    with mp.Pool(args.workers, initializer=_init, initargs=(args.compiler,)) as pool:
        for meta, cat, why, text, status in pool.imap_unordered(_work, items, chunksize=4):
            by_mode[meta["mode"]][cat] += 1
            for tag in ("include", "arith", "maps", "indexed", "keyspell"):
                if tag in meta["tags"]:
                    by_tag[tag][cat] += 1
            statuses[meta["mode"]][status] += 1
            if cat != "match" and not cat.startswith("OK-"):
                examples[cat].append((meta, why, text))
    elapsed = time.time() - t0

    print(f"seed={args.seed} count={args.count} compiler={args.compiler or 'xiryu-forge/bmc_compiler.py'} "
          f"runtime={elapsed:.1f}s")
    for mode in sorted(by_mode):
        n = sum(by_mode[mode].values())
        vac = sum(v for k, v in statuses[mode].items() if k.startswith("VACUOUS"))
        print(f"  {mode:10s} total={n:5d} " +
              " ".join(f"{k}={v}" for k, v in sorted(by_mode[mode].items())))
        print(f"  {'':10s} pipeline: " + " ".join(f"{k}={v}" for k, v in sorted(statuses[mode].items())) +
              f"  (VACUOUS {100.0 * vac / max(n, 1):.1f}%)")
    total = collections.Counter()
    for c in by_mode.values():
        total.update(c)
    print("  ALL        " + " ".join(f"{k}={v}" for k, v in sorted(total.items())))
    for tag, c in sorted(by_tag.items()):
        print(f"  tag {tag:7s} total={sum(c.values())} " + " ".join(f"{k}={v}" for k, v in sorted(c.items())))

    saved = []
    if args.save_repros and examples:
        _init(args.compiler)
        for cat, exs in sorted(examples.items()):
            for meta, why, text in exs[: args.max_shrink]:
                if meta.get("files"):  # multi-file specs are not shrunk; print the tree
                    print(f"  {cat} (multi-file, not saved): index={meta['index']} files={meta['files']!r}")
                    continue
                small = harness.shrink(text, _RUNNER, cat, meta["tags"])
                cat2, why2, _ = harness.classify(small, _RUNNER, meta["tags"])
                p = harness.save_repro(small, cat2, why2, f"seed={args.seed} index={meta['index']}", meta["tags"])
                saved.append(str(p))
                print(f"  repro {cat2}: {p}")
    for cat, exs in sorted(examples.items()):
        meta, why, _ = exs[0]
        print(f"  first {cat}: index={meta['index']} {why[:160]}")
    if args.json:
        Path(args.json).write_text(json.dumps({"seed": args.seed, "count": args.count, "runtime": elapsed,
                                               "by_mode": {m: dict(c) for m, c in by_mode.items()},
                                               "repros": saved}, indent=1))
    return 1 if any(k.startswith("MISMATCH") or k.startswith("GEN") for k in total) else 0


if __name__ == "__main__":
    sys.exit(main())
