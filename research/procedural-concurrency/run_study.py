"""Reproducible runner for Issue #316 (procedural concurrency DSFL & Peterson study)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
MODELS = HERE / "models"
sys.path.insert(0, str(HERE))

from proc_dsfl import (  # noqa: E402
    analyze_atomicity,
    compile_to_xry,
    explore_ast_reference,
    parse_proc,
    reconstruct_trace,
    run_path_a_fault_injection,
    run_xiryu_check,
    verify_correspondence,
)


def _default_xiryu() -> Path:
    exe = ".exe" if os.name == "nt" else ""
    rel = REPO / "xiryu-forge-rs" / "target" / "release" / f"xiryu{exe}"
    if rel.is_file():
        return rel
    return REPO / "xiryu-forge-rs" / "target" / "debug" / f"xiryu{exe}"


def _non_comment_lines(path: Path) -> int:
    count = 0
    for raw in path.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if s and not s.startswith("#"):
            count += 1
    return count


def _run_existing_file(xiryu_bin: Path, args: list[str]) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.run([str(xiryu_bin), *args], cwd=REPO, capture_output=True, text=True, encoding="utf-8", check=False)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    doc = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else None
    res = doc["results"][0] if doc and doc.get("results") else {}
    return {
        "exit_code": proc.returncode,
        "elapsed_ms": elapsed_ms,
        "status": res.get("status", "ERROR"),
        "mode": res.get("mode"),
        "steps": res.get("steps"),
        "scope": res.get("scope", ""),
    }


def run_study(xiryu_bin: Path) -> dict[str, Any]:
    # 1. Peterson 3 variants (exact state counts, correspondence, BMC & k-induction)
    variants = [
        (
            "peterson_atomic",
            MODELS / "peterson_atomic.proc",
            (
                "pc_Worker_0==idle and flag_0",
                "pc_Worker_0!=idle and not flag_0",
                "pc_Worker_1==idle and flag_1",
                "pc_Worker_1!=idle and not flag_1",
                "pc_Worker_0==crit and pc_Worker_1==wait and turn==1",
                "pc_Worker_1==crit and pc_Worker_0==wait and turn==0",
            ),
        ),
        (
            "peterson_flag_then_turn",
            MODELS / "peterson_flag_then_turn.proc",
            (
                "pc_Worker_0==idle and flag_0",
                "pc_Worker_0!=idle and not flag_0",
                "pc_Worker_1==idle and flag_1",
                "pc_Worker_1!=idle and not flag_1",
                "pc_Worker_0==s1 and pc_Worker_1==wait and turn==1",
                "pc_Worker_0==crit and pc_Worker_1==wait and turn==1",
                "pc_Worker_1==s1 and pc_Worker_0==wait and turn==0",
                "pc_Worker_1==crit and pc_Worker_0==wait and turn==0",
            ),
        ),
        (
            "peterson_turn_then_flag",
            MODELS / "peterson_turn_then_flag.proc",
            (),
        ),
    ]

    peterson_results: list[dict[str, Any]] = []
    for name, path, helpers in variants:
        prog = parse_proc(path.read_text(encoding="utf-8"), str(path.relative_to(REPO)))
        ref = explore_ast_reference(prog)
        comp_bmc = compile_to_xry(prog, mode="bmc", steps=10)
        corr = verify_correspondence(prog, comp_bmc)
        bmc_res = run_xiryu_check(xiryu_bin, comp_bmc.text)

        comp_ind_raw = compile_to_xry(prog, mode="induction", steps=1)
        ind_raw_res = run_xiryu_check(xiryu_bin, comp_ind_raw.text)

        ind_helper_res = None
        if helpers:
            comp_ind_h = compile_to_xry(prog, mode="induction", steps=1, helper_invariants=helpers)
            ind_helper_res = run_xiryu_check(xiryu_bin, comp_ind_h.text)

        cex_steps = reconstruct_trace(prog, comp_bmc, bmc_res) if bmc_res["status"] == "VIOLATION" else []
        peterson_results.append({
            "variant": name,
            "proc_lines": _non_comment_lines(path),
            "generated_xry_lines": len([l for l in comp_bmc.text.splitlines() if l.strip() and not l.strip().startswith("#")]),
            "atomic_assumptions": list(comp_bmc.atomic_assumptions),
            "reachable_states": ref["reachable_states"],
            "transitions": ref["transitions"],
            "deadlocks": ref["deadlocks"],
            "correspondence": {
                "status": corr["status"],
                "reason": corr["reason"],
            },
            "bmc": {
                "status": bmc_res["status"],
                "exit_code": bmc_res["exit_code"],
                "steps": bmc_res["steps"],
                "elapsed_ms": bmc_res["elapsed_ms"],
                "scope": bmc_res["scope"],
            },
            "induction_no_helpers": {
                "status": ind_raw_res["status"],
                "exit_code": ind_raw_res["exit_code"],
                "elapsed_ms": ind_raw_res["elapsed_ms"],
            },
            "induction_with_helpers": (
                {
                    "status": ind_helper_res["status"],
                    "exit_code": ind_helper_res["exit_code"],
                    "elapsed_ms": ind_helper_res["elapsed_ms"],
                    "scope": ind_helper_res["scope"],
                }
                if ind_helper_res
                else None
            ),
            "reconstructed_counterexample": cex_steps,
        })

    # 2. Liveness / fairness distinction
    p_atom = parse_proc((MODELS / "peterson_atomic.proc").read_text(encoding="utf-8"), "peterson_atomic.proc")
    p_ft = parse_proc((MODELS / "peterson_flag_then_turn.proc").read_text(encoding="utf-8"), "peterson_flag_then_turn.proc")

    live_atom_fair = compile_to_xry(p_atom, mode="ltl_complete", steps=1, liveness=True, fair_pids=(0, 1))
    live_atom_fair_res = run_xiryu_check(xiryu_bin, live_atom_fair.text, auto_steps=20)

    live_atom_unfair = compile_to_xry(p_atom, mode="ltl_complete", steps=1, liveness=True, fair_pids=(1,))
    live_atom_unfair_res = run_xiryu_check(xiryu_bin, live_atom_unfair.text, auto_steps=12)

    live_ft_fair = compile_to_xry(p_ft, mode="ltl_complete", steps=1, liveness=True, fair_pids=(0, 1))
    live_ft_fair_res = run_xiryu_check(xiryu_bin, live_ft_fair.text, auto_steps=30)

    liveness_results = {
        "peterson_atomic_fair": {
            "status": live_atom_fair_res["status"],
            "exit_code": live_atom_fair_res["exit_code"],
            "steps": live_atom_fair_res["steps"],
            "elapsed_ms": live_atom_fair_res["elapsed_ms"],
            "scope": live_atom_fair_res["scope"],
        },
        "peterson_atomic_unfair": {
            "status": live_atom_unfair_res["status"],
            "exit_code": live_atom_unfair_res["exit_code"],
            "steps": live_atom_unfair_res["steps"],
            "elapsed_ms": live_atom_unfair_res["elapsed_ms"],
            "scope": live_atom_unfair_res["scope"],
            "counterexample": reconstruct_trace(p_atom, live_atom_unfair, live_atom_unfair_res),
        },
        "peterson_flag_then_turn_fair": {
            "status": live_ft_fair_res["status"],
            "exit_code": live_ft_fair_res["exit_code"],
            "steps": live_ft_fair_res["steps"],
            "elapsed_ms": live_ft_fair_res["elapsed_ms"],
            "scope": live_ft_fair_res["scope"],
        },
    }

    # 3. Non-verdict diagnostic: VACUOUS
    p_vac = parse_proc((MODELS / "vacuous_assume.proc").read_text(encoding="utf-8"), "vacuous_assume.proc")
    vac_ref = explore_ast_reference(p_vac)
    vac_comp = compile_to_xry(p_vac, mode="bmc", steps=6)
    vac_corr = verify_correspondence(p_vac, vac_comp)
    vac_res = run_xiryu_check(xiryu_bin, vac_comp.text)

    # 4. De-atomization diagnosis
    p_cta = parse_proc((MODELS / "check_then_act_atomic.proc").read_text(encoding="utf-8"), "check_then_act_atomic.proc")
    deatom_results = {
        "peterson_atomic": analyze_atomicity(p_atom, xiryu_bin, bmc_steps=10),
        "check_then_act_atomic": analyze_atomicity(p_cta, xiryu_bin, bmc_steps=8),
    }

    # 5. Path A compiler fault injection (on non-atomic flag->turn so swapping two statements is semantically observable)
    fault_injection = run_path_a_fault_injection(p_ft)

    # 6. Handwritten baselines comparison
    xry_model = REPO / "examples/poc_peterson/peterson_model.xry"
    xry_safety = REPO / "examples/poc_peterson/peterson_safety.xry"
    xry_liveness = REPO / "examples/poc_peterson/peterson_liveness.xry"
    dsl_model = REPO / "examples/declarative/peterson_model.dsl"
    dsl_safety = REPO / "examples/declarative/peterson_safety.dsl"
    dsl_liveness = REPO / "examples/declarative/peterson_liveness.dsl"

    handwritten = {
        "core_xry": {
            "files": [str(p.relative_to(REPO)) for p in (xry_model, xry_safety, xry_liveness)],
            "model_lines": _non_comment_lines(xry_model),
            "safety_lines": _non_comment_lines(xry_safety),
            "liveness_lines": _non_comment_lines(xry_liveness),
            "manual_pc_vars": 2,
            "duplicated_process_blocks": 2,
            "expresses_write_order_reversal": False,
            "safety_check": _run_existing_file(xiryu_bin, ["check", "--json", str(xry_safety)]),
            "liveness_check": _run_existing_file(xiryu_bin, ["check", "--json", str(xry_liveness)]),
        },
        "declarative_dsl": {
            "files": [str(p.relative_to(REPO)) for p in (dsl_model, dsl_safety, dsl_liveness)],
            "model_lines": _non_comment_lines(dsl_model),
            "safety_lines": _non_comment_lines(dsl_safety),
            "liveness_lines": _non_comment_lines(dsl_liveness),
            "manual_pc_vars": 2,
            "duplicated_process_blocks": 2,
            "expresses_write_order_reversal": False,
            "safety_check": _run_existing_file(
                xiryu_bin,
                ["check", "--domain", "examples/declarative/peterson_dsl.toml", "--json", str(dsl_safety)],
            ),
        },
    }

    return {
        "schema": "xiryu-procedural-concurrency-eval/v1",
        "issue": 316,
        "peterson_variants": peterson_results,
        "liveness": liveness_results,
        "vacuous": {
            "path_b_vacuous": vac_ref["vacuous"],
            "correspondence": vac_corr["status"],
            "xiryu_status": vac_res["status"],
            "exit_code": vac_res["exit_code"],
        },
        "deatomization": deatom_results,
        "fault_injection": fault_injection,
        "handwritten_baselines": handwritten,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Issue #316 procedural concurrency study")
    parser.add_argument("--xiryu", type=Path, default=None, help="Path to native xiryu executable")
    parser.add_argument("--write-results", action="store_true", help="Write results.json next to this script")
    args = parser.parse_args()

    xiryu_bin = (args.xiryu or _default_xiryu()).resolve()
    if not xiryu_bin.is_file():
        sys.exit(f"missing xiryu binary: {xiryu_bin}")

    data = run_study(xiryu_bin)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if args.write_results:
        out = HERE / "results.json"
        out.write_text(text, encoding="utf-8")
        print(f"wrote {out}")
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
