#!/usr/bin/env python3
"""Issue #1 acceptance benchmarks: Rust `xiryu-forge` vs pure Python (`XIRYU_NO_RUST_FORGE=1`).

Measures the quantitative acceptance criteria of Issue #1 that `bench_rust_forge.py` does not:

  cnf       Phase 1  CNF generation throughput only (parse + every phase CNF + DIMACS bytes, no
                     solver). Python: `bmc_compiler` + `runner._dimacs`. Rust: the
                     `xiryu-forge-rs/examples/cnf_throughput.rs` harness. Also checks that both
                     emit byte-identical DIMACS.
  tv        Phase 1  1-step DRAT translation validation (`domain_tv.validate_translation`),
                     including the cadical + xiryu-kernel runs of every obligation.
  explore   Phase 2  explicit BFS (`domain_tv.explore`) with the 60 s deadline of the
                     `--reference-timeout` default: wall time, states, peak RSS. A size both modes
                     finish (default aflow_11f_2c) is included so peak RSS compares the same work.
  tests     Phase 1/3 wall time of `tests/run_tests.py -p <module>` (test_encoder_differential,
                     test_refine, test_structure_audit, test_domain_tv).
  gate      Phase 1  `xiryu.py domain check sql_migration` (full live gate, default sizes).
  refine-cli Phase 3 (#53) `refine` on `examples/refine/{design.xry,requirements.xry,map.txt}`:
                     wall time of the native `xiryu` binary vs `python3 xiryu.py` with the pure
                     Python backend. Both must print `REFINES` and exit 0. Reports native / Python.

Every measurement runs in a fresh subprocess with either `XIRYU_REQUIRE_RUST_FORGE=1` (rust) or
`XIRYU_NO_RUST_FORGE=1` (python), is repeated `--repeat` times (default 3), and the median / min /
max are printed. The two modes alternate one run at a time (python, rust, python, rust, ...), so a
change in host load during a benchmark affects both sides instead of only the mode measured last. Peak RSS is `getrusage` `ru_maxrss` of the worker process (and, in
rust mode, of its `xiryu-forge serve` child, read after the worker is closed and reaped).

Usage:
  python3 benchmarks/bench_issue1_acceptance.py                 # everything (tens of minutes)
  python3 benchmarks/bench_issue1_acceptance.py --only cnf,tv,explore --repeat 3
  python3 benchmarks/bench_issue1_acceptance.py --json out.json

The refine-cli native side runs `xiryu-forge-rs/target/release/xiryu` directly; its `xiryu.py` side
is the pure Python CLI. Every other measurement uses the two backend modes above.

Needs: release builds of xiryu-kernel and xiryu-forge-rs (`cargo build --release`), the example
harness (`cargo build --release --example cnf_throughput` in xiryu-forge-rs), and cadical
(PATH or XIRYU_CADICAL).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FORGE_RS = REPO / "xiryu-forge-rs"
NATIVE_XIRYU = FORGE_RS / "target" / "release" / ("xiryu" + (".exe" if os.name == "nt" else ""))
CNF_HARNESS = FORGE_RS / "target" / "release" / "examples" / ("cnf_throughput" + (".exe" if os.name == "nt" else ""))

# --- workloads --------------------------------------------------------------------------------


def large_aflow(n_flags: int = 16, n_counters: int = 2, cmax: int = 10, horizon: int = 12) -> str:
    """The `16 flags + 2 x 0..10 counters` approval_flow spec of Issue #1 Phase 2.

    Same text as `tests/test_domain_tv.py::_large_spec()` (horizon 12, 149 transitions), which the
    test suite uses to show that the independent Python reference cannot finish within its 3 s test budget."""
    lines = [f"horizon {horizon}", "states s0, s1, s2, s3, sink", "initial s0", "roles r, auditor",
             "flags " + ", ".join(f"f{i}" for i in range(n_flags))] + [f"counter c{j} {cmax}" for j in range(n_counters)]
    for i in range(4):
        lines.append(f"transition mv{i}: s{i} -> s{(i + 1) % 4} by r")
        for j in range(n_flags):
            lines.append(f"transition st{i}_{j}: s{i} -> s{i} by r set f{j}")
            lines.append(f"transition cl{i}_{j}: s{i} -> s{i} by r clear f{j}")
        for j in range(n_counters):
            lines.append(f"transition in{i}_{j}: s{i} -> s{i} by r inc c{j}")
            lines.append(f"transition rs{i}_{j}: s{i} -> s{i} by r reset c{j}")
    lines.append("transition fin: s3 -> sink by auditor when c0 == 8")
    lines.append("deny auditor fin")
    lines += ["assume c1 <= 9", "forbid_state sink", f"forbid_flag f0 when f1 and c0 == {cmax} and c1 >= {cmax}"]
    return "\n".join(lines) + "\n"


def env_aflow(n_flags: int = 13) -> str:
    """`n_flags` flags + 2 x 0..10 counters, horizon 12, n_flags + 2 transitions. With 13 flags this is
    `tests/test_domain_tv.py::_ENV15` (about 213k reachable states)."""
    return "\n".join(
        ["horizon 12", "states q0, q1", "initial q0", "roles r", "flags " + ", ".join(f"b{i}" for i in range(n_flags)),
         "counter c0 10", "counter c1 10"]
        + [f"transition s{i}: q0 -> q0 by r set b{i}" for i in range(n_flags)]
        + ["transition i0: q0 -> q0 by r inc c0", "transition i1: q0 -> q0 by r inc c1", "forbid_state q1"]
    ) + "\n"


def _domain_inputs(name: str) -> tuple[str, str]:
    """Return (domain, source text) for a named workload."""
    if name == "sqlm_expand_contract":
        return "sql_migration", (REPO / "examples/db/expand_contract_safe.sqlm").read_text(encoding="utf-8")
    if name == "aflow_16f_2c":
        return "approval_flow", large_aflow()
    if name.startswith("aflow_") and name.endswith("f_2c") and name[6:-4].isdigit():
        return "approval_flow", env_aflow(int(name[6:-4]))
    raise SystemExit(f"unknown workload {name}")


def _load_domain(domain: str):
    sys.path.insert(0, str(REPO / "xiryu-forge"))
    import domain_engine

    t = domain_engine._load_module(REPO / f"domains/{domain}/translator.py", f"_bench_{domain}_t")
    r = domain_engine._load_module(REPO / f"domains/{domain}/reference.py", f"_bench_{domain}_r")
    return t, r


def _maxrss_mib(who: int) -> float:
    import resource

    v = resource.getrusage(who).ru_maxrss
    return v / (1024 * 1024) if sys.platform == "darwin" else v / 1024


# --- workers (run in a fresh subprocess) ------------------------------------------------------


def worker(kind: str, arg: str, extra: str | None) -> dict:
    import resource

    sys.path.insert(0, str(REPO / "xiryu-forge"))
    import bmc_compiler as bc
    import domain_tv
    import rust_bridge
    import runner

    runner.find_cadical()
    out: dict = {}
    if kind == "cnf-python":
        text = Path(arg).read_text(encoding="utf-8")
        iters = int(extra or "1")
        dump = bytearray()
        phases = clauses = 0
        t0 = time.perf_counter()
        for i in range(iters):
            spec = bc.parse_spec(text)
            cnfs = [bc.sanity_cnf(spec)]
            if spec.mode in ("ltl", "ltl_complete"):
                cnfs.append(bc.fair_run_cnf(spec))
            cnfs.extend(c for _, c in bc.iter_phases(spec))
            for c in cnfs:
                d = runner._dimacs(c)
                if i == 0:
                    dump += d
                    phases += 1
                    clauses += len(c.clauses)
        out = {"seconds": time.perf_counter() - t0, "iterations": iters, "phases": phases, "clauses": clauses,
               "sha256": hashlib.sha256(bytes(dump)).hexdigest(), "dimacs_bytes": len(dump)}
    elif kind in ("tv", "explore"):
        domain, text = _domain_inputs(arg)
        t_mod, r_mod = _load_domain(domain)
        spec = bc.parse_spec(t_mod.translate(text))
        sem = domain_tv.parse_semantics(json.loads(json.dumps(r_mod.semantics(text))))
        rss_before = _maxrss_mib(resource.RUSAGE_SELF)
        t0 = time.perf_counter()
        if kind == "tv":
            res = domain_tv.validate_translation(sem, spec)
            out = {"status": res.status, "obligations": len(getattr(res, "obligations", []) or [])}
        else:
            budget_s = float(extra or "60")
            try:
                r = domain_tv.explore(sem, max_states=50_000_000, deadline=time.monotonic() + budget_s)
                out = {"status": r.status, "states": r.states, "depth": r.depth}
            except domain_tv.ExploreBudget as e:
                out = {"status": f"BUDGET ({e})"}
        out["seconds"] = time.perf_counter() - t0
        rust_bridge.close_worker()
        out["rss_self_before_mib"] = round(rss_before, 1)
        out["rss_self_peak_mib"] = round(_maxrss_mib(resource.RUSAGE_SELF), 1)
        out["rss_children_peak_mib"] = round(_maxrss_mib(resource.RUSAGE_CHILDREN), 1)
    else:
        raise SystemExit(f"unknown worker {kind}")
    return out


# --- driver -----------------------------------------------------------------------------------


def _env(mode: str) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("XIRYU_NO_RUST_FORGE", None)
    env.pop("XIRYU_REQUIRE_RUST_FORGE", None)
    env["XIRYU_NO_RUST_FORGE" if mode == "python" else "XIRYU_REQUIRE_RUST_FORGE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_worker(mode: str, kind: str, arg: str, extra: str | None = None) -> dict:
    cmd = [sys.executable, str(Path(__file__).resolve()), "--worker", kind, arg] + ([extra] if extra else [])
    p = subprocess.run(cmd, cwd=REPO, env=_env(mode), capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"worker {kind} {arg} ({mode}) failed rc={p.returncode}\n{p.stdout}\n{p.stderr}")
    return json.loads(p.stdout.strip().splitlines()[-1])


def _wall(cmd: list[str], mode: str, ok_codes: tuple[int, ...] = (0,)) -> tuple[float, str]:
    t0 = time.perf_counter()
    p = subprocess.run(cmd, cwd=REPO, env=_env(mode), capture_output=True, text=True)
    dt = time.perf_counter() - t0
    if p.returncode not in ok_codes:
        raise RuntimeError(f"{cmd} ({mode}) rc={p.returncode}\n{p.stdout[-3000:]}\n{p.stderr[-3000:]}")
    tail = (p.stdout + p.stderr).strip().splitlines()
    return dt, (tail[-1] if tail else "")


MODES = ("python", "rust")


def _interleaved(repeat: int, run) -> dict[str, list]:
    """`run(mode)` `repeat` times per mode, alternating python and rust one run at a time."""
    out: dict[str, list] = {mode: [] for mode in MODES}
    for _ in range(repeat):
        for mode in MODES:
            out[mode].append(run(mode))
    return out


def _stats(xs: list[float]) -> dict:
    return {"median": statistics.median(xs), "min": min(xs), "max": max(xs), "runs": xs}


def _fmt(s: dict) -> str:
    return f"{s['median']:8.3f}s (min {s['min']:.3f}, max {s['max']:.3f})"


def bench_cnf(repeat: int, results: dict) -> None:
    if not CNF_HARNESS.is_file():
        raise SystemExit(f"missing {CNF_HARNESS}: run `cargo build --release --example cnf_throughput` in xiryu-forge-rs")
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        specs: list[tuple[str, Path, int, int]] = []
        for name in ("sqlm_expand_contract", "aflow_16f_2c"):
            domain, text = _domain_inputs(name)
            t_mod, _ = _load_domain(domain)
            p = tdp / f"{name}.xry"
            p.write_text(t_mod.translate(text), encoding="utf-8")
            specs.append((name, p, 3, 30))
        specs.append(("poc_ltl/liveness_approval (ltl)", REPO / "examples/poc_ltl/liveness_approval.xry", 50, 5000))
        for name, path, it_py, it_rs in specs:
            py_s, rs_s = [], []
            py_info = rs_info = None
            for _ in range(repeat):
                r = _run_worker("python", "cnf-python", str(path), str(it_py))
                py_s.append(r["seconds"] / r["iterations"])
                py_info = r
                dump = tdp / "rs.cnf"
                p = subprocess.run([str(CNF_HARNESS), str(path), str(it_rs), str(dump)], capture_output=True, text=True)
                if p.returncode != 0:
                    raise RuntimeError(p.stderr)
                rr = json.loads(p.stdout)
                rr["sha256"] = hashlib.sha256(dump.read_bytes()).hexdigest()
                rs_s.append(rr["seconds"] / rr["iterations"])
                rs_info = rr
            same = py_info["sha256"] == rs_info["sha256"]
            sp, sr = _stats(py_s), _stats(rs_s)
            results[f"cnf:{name}"] = {"python": sp, "rust": sr, "speedup": sp["median"] / sr["median"],
                                      "identical_dimacs": same, "phases": rs_info["phases"],
                                      "clauses": rs_info["clauses"], "dimacs_bytes": rs_info["dimacs_bytes"]}
            print(f"cnf {name:30s} py {_fmt(sp)} | rs {_fmt(sr)} | x{sp['median'] / sr['median']:.1f} | "
                  f"phases={rs_info['phases']} clauses={rs_info['clauses']} identical_dimacs={same}", flush=True)


def bench_worker_kind(kind: str, names: list[str], repeat: int, results: dict, extra: str | None = None) -> None:
    for name in names:
        per = {}
        all_runs = _interleaved(repeat, lambda mode: _run_worker(mode, kind, name, extra))
        for mode, runs in all_runs.items():
            per[mode] = {"time": _stats([r["seconds"] for r in runs]), "last": runs[-1],
                         "rss_self_peak_mib": statistics.median(r["rss_self_peak_mib"] for r in runs),
                         "rss_children_peak_mib": statistics.median(r["rss_children_peak_mib"] for r in runs),
                         "rss_self_growth_mib": statistics.median(r["rss_self_peak_mib"] - r["rss_self_before_mib"] for r in runs)}
        sp, sr = per["python"]["time"], per["rust"]["time"]
        results[f"{kind}:{name}"] = {**per, "speedup": sp["median"] / sr["median"]}
        lp, lr = per["python"]["last"], per["rust"]["last"]
        print(f"{kind} {name:22s} py {_fmt(sp)} [{lp.get('status')} {lp.get('states', '')}] rss {per['python']['rss_self_peak_mib']:.0f}MiB (+{per['python']['rss_self_growth_mib']:.0f})"
              f" | rs {_fmt(sr)} [{lr.get('status')} {lr.get('states', '')}] rss self {per['rust']['rss_self_peak_mib']:.0f}MiB (+{per['rust']['rss_self_growth_mib']:.0f})"
              f" + forge {per['rust']['rss_children_peak_mib']:.0f}MiB | x{sp['median'] / sr['median']:.1f}", flush=True)


def bench_tests(modules: list[str], repeat: int, results: dict) -> None:
    for mod in modules:
        per = {}
        all_runs = _interleaved(repeat, lambda mode: _wall([sys.executable, "tests/run_tests.py", "-p", mod], mode))
        for mode, runs in all_runs.items():
            per[mode] = {"time": _stats([dt for dt, _ in runs]), "summary": runs[-1][1]}
        sp, sr = per["python"]["time"], per["rust"]["time"]
        results[f"tests:{mod}"] = {**per, "speedup": sp["median"] / sr["median"], "rust_over_python": sr["median"] / sp["median"]}
        print(f"tests {mod:28s} py {_fmt(sp)} | rs {_fmt(sr)} | rs/py {sr['median'] / sp['median']:.2f} | {per['rust']['summary']}", flush=True)


def bench_gate(repeat: int, results: dict) -> None:
    per = {}
    all_runs = _interleaved(repeat, lambda mode: _wall([sys.executable, "xiryu.py", "domain", "check", "sql_migration"], mode))
    for mode, runs in all_runs.items():
        per[mode] = {"time": _stats([dt for dt, _ in runs]), "summary": runs[-1][1]}
    sp, sr = per["python"]["time"], per["rust"]["time"]
    results["gate:sql_migration"] = {**per, "speedup": sp["median"] / sr["median"]}
    print(f"gate domain check sql_migration  py {_fmt(sp)} | rs {_fmt(sr)} | x{sp['median'] / sr['median']:.2f}", flush=True)


def bench_refine_cli(repeat: int, results: dict) -> None:
    """Issue #53 metric: native `xiryu refine` / Python CLI `xiryu.py refine` on the fixed example."""
    if not NATIVE_XIRYU.is_file():
        raise SystemExit(f"missing {NATIVE_XIRYU}: run `cargo build --release` in xiryu-forge-rs")
    ex = REPO / "examples" / "refine"
    args = ["refine", str(ex / "design.xry"), str(ex / "requirements.xry"), str(ex / "map.txt")]
    cmds = {"python": [sys.executable, "xiryu.py", *args], "rust": [str(NATIVE_XIRYU), *args]}

    def run(mode: str) -> tuple[float, str]:
        # Check the exit code and the verdict line on stdout separately; stderr is only
        # diagnostic output for a failure (a warning there must not decide the verdict).
        t0 = time.perf_counter()
        p = subprocess.run(cmds[mode], cwd=REPO, env=_env(mode), capture_output=True, text=True)
        dt = time.perf_counter() - t0
        out = p.stdout.strip().splitlines()
        verdict = out[-1].strip() if out else ""
        if p.returncode != 0 or verdict != "REFINES":
            raise RuntimeError(f"refine ({mode}) rc={p.returncode}, last stdout line {verdict!r}, expected rc=0 and "
                               f"'REFINES'\n{p.stdout[-3000:]}\n{p.stderr[-3000:]}")
        return dt, verdict

    all_runs = _interleaved(repeat, run)
    per = {("python_cli" if mode == "python" else "native"): {"time": _stats([dt for dt, _ in runs]), "summary": runs[-1][1]}
           for mode, runs in all_runs.items()}
    sp, sn = per["python_cli"]["time"], per["native"]["time"]
    results["refine_cli:examples/refine"] = {**per, "native_over_python": sn["median"] / sp["median"]}
    print(f"refine-cli examples/refine        py-cli {_fmt(sp)} | native {_fmt(sn)} | native/py {sn['median'] / sp['median']:.3f}", flush=True)


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "--worker":
        print(json.dumps(worker(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None)))
        return
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", default="cnf,tv,explore,tests,gate,refine-cli")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--tests", default="test_encoder_differential.py,test_refine.py,test_structure_audit.py,test_domain_tv.py")
    ap.add_argument("--explore", default="aflow_11f_2c,aflow_13f_2c,aflow_16f_2c",
                    help="explore workloads: aflow_16f_2c (Issue #1 Phase 2 spec) or aflow_<N>f_2c (N flags, 2 counters)")
    ap.add_argument("--json", type=Path)
    a = ap.parse_args()
    only = set(a.only.split(","))
    results: dict = {"machine": {"cpus": os.cpu_count(), "platform": sys.platform, "python": sys.version.split()[0]},
                     "repeat": a.repeat}
    print(f"# repeat={a.repeat} cpus={os.cpu_count()} python={sys.version.split()[0]}", flush=True)
    if "cnf" in only:
        bench_cnf(a.repeat, results)
    if "tv" in only:
        bench_worker_kind("tv", ["sqlm_expand_contract", "aflow_16f_2c"], a.repeat, results)
    if "explore" in only:
        bench_worker_kind("explore", a.explore.split(","), a.repeat, results, extra="60")
    if "tests" in only:
        bench_tests(a.tests.split(","), a.repeat, results)
    if "gate" in only:
        bench_gate(a.repeat, results)
    if "refine-cli" in only:
        bench_refine_cli(a.repeat, results)
    if a.json:
        a.json.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
