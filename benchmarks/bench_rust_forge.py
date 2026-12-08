#!/usr/bin/env python3
"""Reproducible A/B benchmark comparing Python `xiryu-forge` vs Rust `xiryu-forge-rs`."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "xiryu-forge"))

import bmc_compiler as bc  # noqa: E402
import domain_engine  # noqa: E402
import domain_tv  # noqa: E402
import refine  # noqa: E402
import runner  # noqa: E402
import structure_audit  # noqa: E402
import tempfile  # noqa: E402


def _make_bfs_sem(n_flags: int, c_max: int, horizon: int):
    vars_ = [{"name": f"f{i}", "kind": "bool"} for i in range(n_flags)] + [
        {"name": "c", "kind": "int", "values": list(range(c_max + 1))}
    ]
    init = ["and"] + [["cur", f"f{i}", False] for i in range(n_flags)] + [["cur", "c", 0]]
    trans = []
    for i in range(n_flags):
        unch = [
            [
                "or",
                ["and", ["cur", f"f{j}", False], ["next", f"f{j}", False]],
                ["and", ["cur", f"f{j}", True], ["next", f"f{j}", True]],
            ]
            for j in range(n_flags)
            if j != i
        ]
        unch_c = [
            ["or"] + [["and", ["cur", "c", v], ["next", "c", v]] for v in range(c_max + 1)]
        ]
        rel = ["and", ["cur", f"f{i}", False], ["next", f"f{i}", True]] + unch + unch_c
        trans.append({"name": f"set_{i}", "rel": rel})
    return domain_tv.parse_semantics({
        "mode": "bmc",
        "horizon": horizon,
        "vars": vars_,
        "init": init,
        "assume": True,
        "bad": False,
        "transitions": trans,
    })


def _time_mode(mode: str, fn) -> tuple[float, object]:
    old_no = os.environ.get("XIRYU_NO_RUST_FORGE")
    old_req = os.environ.get("XIRYU_REQUIRE_RUST_FORGE")
    try:
        if mode == "python":
            os.environ["XIRYU_NO_RUST_FORGE"] = "1"
            os.environ.pop("XIRYU_REQUIRE_RUST_FORGE", None)
        else:
            os.environ.pop("XIRYU_NO_RUST_FORGE", None)
            os.environ["XIRYU_REQUIRE_RUST_FORGE"] = "1"
        t0 = time.perf_counter()
        res = fn()
        return time.perf_counter() - t0, res
    finally:
        if old_no is None:
            os.environ.pop("XIRYU_NO_RUST_FORGE", None)
        else:
            os.environ["XIRYU_NO_RUST_FORGE"] = old_no
        if old_req is None:
            os.environ.pop("XIRYU_REQUIRE_RUST_FORGE", None)
        else:
            os.environ["XIRYU_REQUIRE_RUST_FORGE"] = old_req


def _bench_subprocess(label: str, cmd: list[str]) -> None:
    results = {}
    for mode in ("python", "rust"):
        env = os.environ.copy()
        if mode == "python":
            env["XIRYU_NO_RUST_FORGE"] = "1"
            env.pop("XIRYU_REQUIRE_RUST_FORGE", None)
        else:
            env.pop("XIRYU_NO_RUST_FORGE", None)
            env["XIRYU_REQUIRE_RUST_FORGE"] = "1"
        t0 = time.perf_counter()
        proc = subprocess.run([sys.executable, str(REPO / "xiryu.py"), *cmd], cwd=REPO, env=env, capture_output=True, text=True)
        dt = time.perf_counter() - t0
        if proc.returncode != 0:
            raise RuntimeError(f"{label} ({mode}) failed rc={proc.returncode}:\n{proc.stdout}\n{proc.stderr}")
        results[mode] = dt
    sp = results["python"] / results["rust"]
    print(f"{label:42s} | Python: {results['python']:6.2f}s | Rust: {results['rust']:6.2f}s | {sp:5.2f}x")


def _make_structure_12_actions(tmp_path: Path) -> Path:
    lines = ["mode bmc", "steps 1"]
    for i in range(12):
        lines.append(f"var f{i}")
    lines.append("init " + " and ".join(f"not f{i}" for i in range(12)))
    for i in range(12):
        unch = " and ".join(f"(next.f{j} <-> f{j})" for j in range(12) if j != i)
        lines.append(f"action a{i}: not f{i} => next.f{i} and {unch}")
    lines.append("forbid false")
    p = tmp_path / "struct_12.xry"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def _make_structure_large_bfs(tmp_path: Path) -> Path:
    # 12 flags with single toggle transitions from all-false + cyclic traps (~4,096 states BFS+SCC)
    lines = ["mode bmc", "steps 1"]
    for i in range(12):
        lines.append(f"var f{i}")
    lines.append("init " + " and ".join(f"not f{i}" for i in range(12)))
    for i in range(6):
        unch = " and ".join(f"(next.f{j} <-> f{j})" for j in range(12) if j != i)
        lines.append(f"action set{i}: not f{i} => next.f{i} and {unch}")
    for i in range(6, 12):
        unch = " and ".join(f"(next.f{j} <-> f{j})" for j in range(12) if j != i)
        lines.append(f"action flip{i}: f0 => (next.f{i} <-> not f{i}) and {unch}")
    lines.append("forbid false")
    p = tmp_path / "struct_bfs.xry"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def main() -> None:
    runner.find_cadical()

    # In-process specs
    trans_sqlm = domain_engine._load_module(REPO / "domains/sql_migration/translator.py", "_b_sql_t")
    ref_sqlm = domain_engine._load_module(REPO / "domains/sql_migration/reference.py", "_b_sql_r")
    sqlm_txt = (REPO / "examples/db/expand_contract_safe.sqlm").read_text(encoding="utf-8")
    sqlm_xry = trans_sqlm.translate(sqlm_txt)
    sqlm_spec = bc.parse_spec(sqlm_xry)
    sqlm_sem = domain_tv.parse_semantics(json.loads(json.dumps(ref_sqlm.semantics(sqlm_txt))))

    bfs_sem = _make_bfs_sem(14, 7, 6)

    ref_ex = REPO / "examples/refine"
    ref_design = bc.parse_spec((ref_ex / "design.xry").read_text(encoding="utf-8"))
    ref_req = bc.parse_spec((ref_ex / "requirements.xry").read_text(encoding="utf-8"))
    ref_map = refine.parse_mapping((ref_ex / "map.txt").read_text(encoding="utf-8"), ref_design, ref_req)

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        struct12_p = _make_structure_12_actions(td_p)
        struct_bfs_p = _make_structure_large_bfs(td_p)

        print(f"{'Benchmark':42s} | {'Python':>14s} | {'Rust':>12s} | Speedup")
        print("-" * 86)

        for label, fn in (
            ("verify_spec: expand_contract_safe.sqlm", lambda: runner.verify_spec(sqlm_spec)),
            ("1-step TV: expand_contract_safe.sqlm", lambda: domain_tv.validate_translation(sqlm_sem, sqlm_spec)),
            ("explore BFS (14 flags+c0..7, h=6, ~14.7k)", lambda: domain_tv.explore(bfs_sem, max_states=100_000)),
            ("refine: examples/refine x20", lambda: [list(refine.obligations(ref_design, ref_req, ref_map)) for _ in range(20)][-1][-1]),
            ("structure: 12-action pairwise DRAT+BFS", lambda: structure_audit.audit_structure(struct12_p, max_states=500)),
            ("structure: large BFS+Tarjan SCC (12f)", lambda: structure_audit.audit_structure(struct_bfs_p, checks="scc", max_states=10_000)),
        ):
            tp, rp = _time_mode("python", fn)
            tr, rr = _time_mode("rust", fn)
            if getattr(rp, "status", None) != getattr(rr, "status", None):
                raise AssertionError(f"status mismatch on {label}: {rp} vs {rr}")
            print(f"{label:42s} | Python: {tp:6.2f}s | Rust: {tr:6.2f}s | {tp/tr:5.2f}x")

        _bench_subprocess(
            "CLI domain check sql_migration (bounded)",
            ["domain", "check", "--count", "75", "--fresh-count", "35", "sql_migration"],
        )
        _bench_subprocess(
            "CLI domain check approval_flow (bounded)",
            ["domain", "check", "--count", "75", "--fresh-count", "25", "approval_flow"],
        )


if __name__ == "__main__":
    main()
