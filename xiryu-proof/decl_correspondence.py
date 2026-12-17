#!/usr/bin/env python3
"""Reproducible Lean <-> Rust correspondence & fault-injection check for Issue #165.

Verifies the minimal declarative DSFL fragment (Bool state vars, initial conditions,
optional static assumptions, guarded 1-step transitions with implicit framing, single
safety `forbid` condition) across two independent checks:

  1. Exact CNF correspondence: compares `xiryu-proof/XiryuDeclSoundness.lean`'s
     `compileDeclStep1` / `compileDeclStep1NumVars` (evaluated via Lean `#eval`) clause-for-clause
     and variable-count-for-variable-count against the real Rust pipeline
     (`xiryu-decl-ir` -> `xiryu-decl-xry` -> `xry_parser` -> `cnf::build_safety(_, 1, true, false)`)
     via `xiryu-forge-rs/examples/decl_cnf_dump.rs`.

  2. Exhaustive state-pair equisatisfiability: for every concrete state pair `(s0, s1)`
     in `{false, true}^(2n)`, checks that direct fragment semantics holds iff fixing
     state variables `1..2n` extends to a satisfying assignment of the auxiliary CNF
     variables emitted by Rust.

  3. Fault-injection calibration: injects deliberate bugs (`guard-inversion`,
     `missing-frame`, `drop-init`, `negate-forbid`) into the Rust pipeline and verifies
     that EVERY fault is caught both by the Lean-vs-Rust CNF diff and by a concrete
     state-pair semantic witness `(s0, s1)`.

Note: this script produces reproducible empirical correspondence evidence for the tested
corpus and random generator; it is NOT a machine-checked refinement proof of Rust code.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
PROOF_DIR = Path(__file__).resolve().parent
LEAN_FILE = PROOF_DIR / "XiryuDeclSoundness.lean"


CORPUS: list[tuple[str, str]] = [
    (
        "ex_safe_2var",
        """
var a
var b
init not a and not b
action flip_a: not a => next.a
action idle: true => true
forbid a and b
mode bmc
steps 1
""",
    ),
    (
        "ex_viol_2var",
        """
var a
var b
init not a and b
action flip_a: not a => next.a
forbid a and b
mode bmc
steps 1
""",
    ),
    (
        "flags_and_assume_safe",
        """
flags a, b, c
init not a and not b and not c
assume not (a and c)
action set_a: not c => next.a
action set_c: not a => next.c
action toggle_b: true => next.b <-> not b
forbid a and c
mode bmc
steps 1
""",
    ),
    (
        "implication_and_iff_viol",
        """
var a
var b
var c
init a <-> b
init not c
assume a -> b
action step1: (a <-> b) => (next.c and (next.a <-> not a))
action noop: true => true
forbid c and (a -> not b)
mode bmc
steps 1
""",
    ),
    (
        "compound_or_distribution",
        """
flags a, b, c
init not a and not b and not c
action pick: (not a or (b and c)) => (next.a or (next.b and next.c))
forbid b and c
mode bmc
steps 1
""",
    ),
    (
        "compound_or_general_tseitin",
        """
flags a, b, c
init not a and not b and not c
action branch: ((a and b) or (not a and not b)) => ((next.a and next.b) or (next.b and next.c))
action stay: true => true
forbid a and b and c
mode bmc
steps 1
""",
    ),
    (
        "and_guard_factoring_and_deep_nnf",
        """
flags a, b, c
init not (a or b)
init not c
action guarded: not (a and b and c) => ((a and b) -> next.c) and (not a -> next.a)
forbid a and c
mode bmc
steps 1
""",
    ),
    (
        "tautology_and_const_folding",
        """
flags a, b
init not a and not b
action always_ok: (a or true) => (next.a or true) and next.b
action dead: false => next.a
forbid b and not a
mode bmc
steps 1
""",
    ),
    (
        "four_var_multi_action_safe",
        """
flags a, b, c, d
init not a and not b and not c and not d
assume (a and b) -> c
action step_a: not d => next.a
action step_b: a => next.b
action step_d: not a => next.d
action sync_cd: b => next.c and next.d
forbid a and b and d
mode bmc
steps 1
""",
    ),
    (
        "zero_frame_all_vars_modified",
        """
flags a, b
init not a and not b
action swap_all: not a => next.a and (next.b <-> a)
forbid a and b
mode bmc
steps 1
""",
    ),
]


FAULT_CASES: list[tuple[str, str, str]] = [
    (
        "guard-inversion",
        "unlock_guard_safe",
        """
var a
var b
init not a and not b
action unlock: a => next.b
action idle: true => true
forbid b
mode bmc
steps 1
""",
    ),
    (
        "missing-frame",
        "frame_preserves_b",
        """
var a
var b
init not a and not b
action flip_a: not a => next.a
action idle: true => true
forbid a and b
mode bmc
steps 1
""",
    ),
    (
        "drop-init",
        "init_blocks_violation",
        """
var a
var b
init not a and not b
action flip_a: not a => next.a
forbid a and b
mode bmc
steps 1
""",
    ),
    (
        "negate-forbid",
        "forbid_negated",
        """
var a
var b
init not a and not b
action flip_a: not a => next.a
forbid a and b
mode bmc
steps 1
""",
    ),
]


def find_dump_bin(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise SystemExit(f"dump binary not found: {p}")
        return p
    candidates = [
        REPO_ROOT / "xiryu-forge-rs/target/release/examples/decl_cnf_dump",
        REPO_ROOT / "xiryu-forge-rs/target/debug/examples/decl_cnf_dump",
    ]
    for p in candidates:
        if p.is_file():
            return p
    raise SystemExit(
        "decl_cnf_dump binary not found; build it with:\n"
        "  (cd xiryu-forge-rs && cargo build --release --example decl_cnf_dump)"
    )


def find_lean_bin(explicit: str | None) -> str:
    if explicit:
        p = Path(explicit)
        return str(p.resolve()) if p.is_file() else explicit
    found = shutil.which("lean")
    if found:
        return found
    elan = Path.home() / ".elan/bin/lean"
    if elan.is_file():
        return str(elan)
    raise SystemExit("lean executable not found on PATH or in ~/.elan/bin/lean")


def run_rust_dump(dump_bin: Path, dsl_source: str, fault: str = "none") -> dict[str, Any]:
    proc = subprocess.run(
        [str(dump_bin), "--domain", "protocol", "--fault", fault, "-"],
        input=dsl_source,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"decl_cnf_dump failed (rc={proc.returncode}, fault={fault}):\n{proc.stderr}\n--- spec ---\n{dsl_source}"
        )
    return json.loads(proc.stdout)


def eval_bexpr(expr: list[Any], s0: list[bool], s1: list[bool]) -> bool:
    tag = expr[0]
    if tag == "const":
        return bool(expr[1])
    if tag == "lit":
        pos, is_next, idx = bool(expr[1]), bool(expr[2]), int(expr[3])
        val = s1[idx] if is_next else s0[idx]
        return val if pos else (not val)
    if tag == "not":
        return not eval_bexpr(expr[1], s0, s1)
    if tag == "and":
        return all(eval_bexpr(it, s0, s1) for it in expr[1])
    if tag == "or":
        return any(eval_bexpr(it, s0, s1) for it in expr[1])
    if tag == "imp":
        return (not eval_bexpr(expr[1], s0, s1)) or eval_bexpr(expr[2], s0, s1)
    if tag == "iff":
        return eval_bexpr(expr[1], s0, s1) == eval_bexpr(expr[2], s0, s1)
    raise ValueError(f"unknown expr tag: {tag}")


def eval_fragment_step1_violation(frag: dict[str, Any], s0: list[bool], s1: list[bool]) -> bool:
    n = int(frag["num_vars"])
    if not all(eval_bexpr(e, s0, s0) for e in frag["inits"]):
        return False
    if not all(eval_bexpr(e, s0, s0) for e in frag["assumes"]):
        return False
    if not all(eval_bexpr(e, s1, s1) for e in frag["assumes"]):
        return False
    if not eval_bexpr(frag["forbid"], s1, s1):
        return False
    for act in frag["actions"]:
        if not eval_bexpr(act["guard"], s0, s0):
            continue
        if not eval_bexpr(act["effect"], s0, s1):
            continue
        mod = set(int(i) for i in act["modified"])
        if all((i in mod) or (s1[i] == s0[i]) for i in range(n)):
            return True
    return False


def unit_propagate(
    clauses: list[list[int]], assign: list[bool | None], trail: list[int]
) -> bool:
    while True:
        propagated = False
        for cl in clauses:
            sat = False
            unassigned = 0
            last_lit = 0
            for lit in cl:
                v = abs(lit)
                pos = lit > 0
                val = assign[v]
                if val is not None:
                    if val == pos:
                        sat = True
                        break
                else:
                    unassigned += 1
                    last_lit = lit
            if sat:
                continue
            if unassigned == 0:
                return False
            if unassigned == 1:
                v = abs(last_lit)
                assign[v] = last_lit > 0
                trail.append(v)
                propagated = True
        if not propagated:
            return True


def dpll_sat(clauses: list[list[int]], assign: list[bool | None]) -> bool:
    trail: list[int] = []
    if not unit_propagate(clauses, assign, trail):
        for v in trail:
            assign[v] = None
        return False

    branch_var: int | None = None
    for cl in clauses:
        sat = False
        first_unassigned: int | None = None
        for lit in cl:
            v = abs(lit)
            pos = lit > 0
            val = assign[v]
            if val is not None:
                if val == pos:
                    sat = True
                    break
            elif first_unassigned is None:
                first_unassigned = v
        if not sat:
            branch_var = first_unassigned
            break

    if branch_var is None:
        res = True
    else:
        assign[branch_var] = True
        if dpll_sat(clauses, assign):
            res = True
        else:
            assign[branch_var] = False
            res = dpll_sat(clauses, assign)
        assign[branch_var] = None

    for v in trail:
        assign[v] = None
    return res


def cnf_has_aux_extension(
    num_vars: int, clauses: list[list[int]], n: int, s0: list[bool], s1: list[bool]
) -> bool:
    assign: list[bool | None] = [None] * (num_vars + 1)
    for i in range(n):
        assign[i + 1] = s0[i]
        assign[n + i + 1] = s1[i]
    return dpll_sat(clauses, assign)


def find_state_pair_mismatch(
    frag: dict[str, Any], num_vars: int, clauses: list[list[int]]
) -> tuple[list[bool], list[bool], bool, bool] | None:
    n = int(frag["num_vars"])
    total = 1 << n
    for b0 in range(total):
        s0 = [bool((b0 >> i) & 1) for i in range(n)]
        for b1 in range(total):
            s1 = [bool((b1 >> i) & 1) for i in range(n)]
            sem_v = eval_fragment_step1_violation(frag, s0, s1)
            cnf_v = cnf_has_aux_extension(num_vars, clauses, n, s0, s1)
            if sem_v != cnf_v:
                return (s0, s1, sem_v, cnf_v)
    return None


def gen_random_expr(
    rng: random.Random, names: list[str], allow_next: bool, depth: int
) -> str:
    if depth <= 0 or rng.random() < 0.35:
        r = rng.random()
        if r < 0.12:
            return rng.choice(["true", "false"])
        v = rng.choice(names)
        if allow_next and rng.random() < 0.55:
            tok = f"next.{v}"
        else:
            tok = v
        return f"(not {tok})" if rng.random() < 0.4 else tok

    op = rng.choice(["not", "and", "or", "imp", "iff"])
    if op == "not":
        return f"(not {gen_random_expr(rng, names, allow_next, depth - 1)})"
    if op == "and":
        k = rng.choice([2, 2, 3])
        parts = [gen_random_expr(rng, names, allow_next, depth - 1) for _ in range(k)]
        return "(" + " and ".join(parts) + ")"
    if op == "or":
        k = rng.choice([2, 2, 3])
        parts = [gen_random_expr(rng, names, allow_next, depth - 1) for _ in range(k)]
        return "(" + " or ".join(parts) + ")"
    if op == "imp":
        a = gen_random_expr(rng, names, allow_next, depth - 1)
        b = gen_random_expr(rng, names, allow_next, depth - 1)
        return f"({a} -> {b})"
    a = gen_random_expr(rng, names, allow_next, depth - 1)
    b = gen_random_expr(rng, names, allow_next, depth - 1)
    return f"({a} <-> {b})"


def gen_random_spec(rng: random.Random, idx: int) -> tuple[str, str]:
    n = rng.choice([2, 3, 3, 4])
    names = [f"v{i}" for i in range(n)]
    lines: list[str] = []
    use_flags = rng.random() < 0.35
    if use_flags:
        lines.append("flags " + ", ".join(names))
    else:
        for nm in names:
            lines.append(f"var {nm}")
    num_inits = rng.choice([1, 2])
    for _ in range(num_inits):
        lines.append("init " + gen_random_expr(rng, names, False, 2))
    if rng.random() < 0.6:
        lines.append("assume " + gen_random_expr(rng, names, False, 2))
    num_actions = rng.choice([1, 2, 3])
    for ai in range(num_actions):
        guard = gen_random_expr(rng, names, False, 2)
        effect = gen_random_expr(rng, names, True, 2)
        lines.append(f"action a{ai}: {guard} => {effect}")
    forbid = gen_random_expr(rng, names, False, 2)
    lines.append(f"forbid {forbid}")
    lines.append("mode bmc")
    lines.append("steps 1")
    return (f"rand_{idx:02d}_n{n}", "\n".join(lines) + "\n")


def bexpr_to_lean(expr: list[Any]) -> str:
    tag = expr[0]
    if tag == "const":
        return f"(.const {'true' if expr[1] else 'false'})"
    if tag == "lit":
        pos = "true" if expr[1] else "false"
        is_next = "true" if expr[2] else "false"
        return f"(.lit {pos} {is_next} {int(expr[3])})"
    if tag == "not":
        return f"(.not {bexpr_to_lean(expr[1])})"
    if tag == "and":
        items = ", ".join(bexpr_to_lean(x) for x in expr[1])
        return f"(.and [{items}])"
    if tag == "or":
        items = ", ".join(bexpr_to_lean(x) for x in expr[1])
        return f"(.or [{items}])"
    if tag == "imp":
        return f"(.imp {bexpr_to_lean(expr[1])} {bexpr_to_lean(expr[2])})"
    if tag == "iff":
        return f"(.iff {bexpr_to_lean(expr[1])} {bexpr_to_lean(expr[2])})"
    raise ValueError(f"unknown expr tag: {tag}")


def frag_to_lean(frag: dict[str, Any]) -> str:
    inits = ", ".join(bexpr_to_lean(e) for e in frag["inits"])
    assumes = ", ".join(bexpr_to_lean(e) for e in frag["assumes"])
    acts = []
    for act in frag["actions"]:
        mods = ", ".join(str(int(m)) for m in act["modified"])
        acts.append(
            f"{{ guard := {bexpr_to_lean(act['guard'])}, "
            f"effect := {bexpr_to_lean(act['effect'])}, "
            f"modified := [{mods}] }}"
        )
    return (
        f"{{ numVars := {int(frag['num_vars'])}, "
        f"inits := [{inits}], "
        f"assumes := [{assumes}], "
        f"actions := [{', '.join(acts)}], "
        f"forbid := {bexpr_to_lean(frag['forbid'])} }}"
    )


def eval_specs_in_lean(lean_bin: str, frags: list[dict[str, Any]]) -> list[tuple[int, list[list[int]]]]:
    base_src = LEAN_FILE.read_text(encoding="utf-8")
    snippet_lines = [
        "",
        "namespace DeclSoundness",
        "private def formatIntList (xs : List Int) : String :=",
        '  "[" ++ String.intercalate "," (xs.map toString) ++ "]"',
        "private def formatCnfJson (cnf : CNF) : String :=",
        '  "[" ++ String.intercalate "," ((cnfToDimacsList cnf).map formatIntList) ++ "]"',
        "private def evalBatch : IO Unit := do",
    ]
    for idx, frag in enumerate(frags):
        snippet_lines.append(f"  let s{idx} : FragSpec := {frag_to_lean(frag)}")
        snippet_lines.append(
            f'  IO.println s!"CORR:{idx}:{{compileDeclStep1NumVars s{idx}}}:{{formatCnfJson (compileDeclStep1 s{idx})}}"'
        )
    snippet_lines.append("#eval evalBatch")
    snippet_lines.append("end DeclSoundness")
    snippet_lines.append("")

    with tempfile.TemporaryDirectory(prefix="xiryu_decl_corr_") as tmpdir:
        tmp_path = Path(tmpdir)
        shutil.copy(PROOF_DIR / "lean-toolchain", tmp_path / "lean-toolchain")
        tmp_lean = tmp_path / "CorrCheck.lean"
        tmp_lean.write_text(base_src + "\n".join(snippet_lines), encoding="utf-8")
        proc = subprocess.run(
            [lean_bin, str(tmp_lean)],
            cwd=tmp_path,
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Lean evaluation failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )

    results: dict[int, tuple[int, list[list[int]]]] = {}
    for line in proc.stdout.splitlines():
        if line.startswith("CORR:"):
            _, idx_s, nv_s, clauses_s = line.split(":", 3)
            results[int(idx_s)] = (int(nv_s), json.loads(clauses_s))

    if len(results) != len(frags):
        raise RuntimeError(f"Expected {len(frags)} Lean CORR lines, got {len(results)}")
    return [results[i] for i in range(len(frags))]


def main() -> int:
    ap = argparse.ArgumentParser(description="Lean <-> Rust declarative DSFL correspondence checker")
    ap.add_argument("--dump-bin", default=None, help="Path to compiled decl_cnf_dump example binary")
    ap.add_argument("--lean", default=None, help="Path to lean executable")
    ap.add_argument("--seed", type=int, default=165, help="PRNG seed for random fragment specs")
    ap.add_argument("--random-count", type=int, default=25, help="Number of random fragment specs")
    ap.add_argument("--skip-lean", action="store_true", help="Skip Lean #eval CNF comparison")
    args = ap.parse_args()

    dump_bin = find_dump_bin(args.dump_bin)
    lean_bin = None if args.skip_lean else find_lean_bin(args.lean)

    rng = random.Random(args.seed)
    all_specs: list[tuple[str, str]] = list(CORPUS)
    for i in range(args.random_count):
        all_specs.append(gen_random_spec(rng, i))

    # 1. Run Rust dump + exhaustive state-pair semantic check on every clean spec
    rust_dumps: list[dict[str, Any]] = []
    total_pairs = 0
    for name, src in all_specs:
        dump = run_rust_dump(dump_bin, src, fault="none")
        rust_dumps.append(dump)
        frag = dump["fragment"]
        n = int(frag["num_vars"])
        total_pairs += 1 << (2 * n)
        mismatch = find_state_pair_mismatch(frag, int(dump["num_vars"]), dump["clauses"])
        if mismatch is not None:
            s0, s1, sem_v, cnf_v = mismatch
            print(
                f"FAIL [{name}]: semantic mismatch at s0={s0}, s1={s1} "
                f"(fragment_sem={sem_v}, rust_cnf={cnf_v})",
                file=sys.stderr,
            )
            return 1

    # Also collect clean fragments for fault-injection cases
    fault_clean_dumps: list[dict[str, Any]] = []
    fault_bad_dumps: list[dict[str, Any]] = []
    for fault, fname, src in FAULT_CASES:
        clean_d = run_rust_dump(dump_bin, src, fault="none")
        bad_d = run_rust_dump(dump_bin, src, fault=fault)
        fault_clean_dumps.append(clean_d)
        fault_bad_dumps.append(bad_d)
        # Clean case must have zero mismatch
        cm = find_state_pair_mismatch(
            clean_d["fragment"], int(clean_d["num_vars"]), clean_d["clauses"]
        )
        if cm is not None:
            print(f"FAIL [fault-base/{fname}]: clean spec had mismatch {cm}", file=sys.stderr)
            return 1

    # 2. Exact Lean <-> Rust CNF check (single batched Lean invocation)
    lean_exact_checked = 0
    fault_lean_caught = 0
    if lean_bin is not None:
        all_frags = [d["fragment"] for d in rust_dumps] + [
            d["fragment"] for d in fault_clean_dumps
        ]
        lean_results = eval_specs_in_lean(lean_bin, all_frags)
        for i, (name, _src) in enumerate(all_specs):
            rust_nv = int(rust_dumps[i]["num_vars"])
            rust_cl = rust_dumps[i]["clauses"]
            lean_nv, lean_cl = lean_results[i]
            if rust_nv != lean_nv or rust_cl != lean_cl:
                print(
                    f"FAIL [{name}]: exact Lean vs Rust CNF mismatch!\n"
                    f"  Lean: num_vars={lean_nv}, clauses={lean_cl}\n"
                    f"  Rust: num_vars={rust_nv}, clauses={rust_cl}",
                    file=sys.stderr,
                )
                return 1
            lean_exact_checked += 1

        # Verify clean fault bases match Lean, and faulty Rust CNFs differ from Lean
        base_offset = len(all_specs)
        for fi, (fault, fname, _src) in enumerate(FAULT_CASES):
            lean_nv, lean_cl = lean_results[base_offset + fi]
            clean_nv = int(fault_clean_dumps[fi]["num_vars"])
            clean_cl = fault_clean_dumps[fi]["clauses"]
            if clean_nv != lean_nv or clean_cl != lean_cl:
                print(
                    f"FAIL [fault-base/{fname}]: clean Rust CNF != Lean CNF",
                    file=sys.stderr,
                )
                return 1
            bad_nv = int(fault_bad_dumps[fi]["num_vars"])
            bad_cl = fault_bad_dumps[fi]["clauses"]
            if bad_nv == lean_nv and bad_cl == lean_cl:
                print(
                    f"FAIL [fault/{fault}]: injected fault was NOT detected by Lean-vs-Rust CNF diff!",
                    file=sys.stderr,
                )
                return 1
            fault_lean_caught += 1

    # 3. Verify every injected fault is ALSO caught by exhaustive state-pair semantics
    fault_sem_caught = 0
    fault_reports: list[str] = []
    for fi, (fault, fname, _src) in enumerate(FAULT_CASES):
        frag = fault_clean_dumps[fi]["fragment"]
        bad_d = fault_bad_dumps[fi]
        mismatch = find_state_pair_mismatch(frag, int(bad_d["num_vars"]), bad_d["clauses"])
        if mismatch is None:
            print(
                f"FAIL [fault/{fault} on {fname}]: injected fault escaped state-pair check!",
                file=sys.stderr,
            )
            return 1
        s0, s1, sem_v, cnf_v = mismatch
        fault_sem_caught += 1
        fault_reports.append(
            f"  - fault={fault} ({fname}): CAUGHT at s0={s0}, s1={s1} "
            f"(clean_sem={sem_v}, faulty_rust_cnf={cnf_v})"
        )

    print(
        f"[decl_correspondence] OK: "
        f"corpus={len(CORPUS)}, random={args.random_count} (seed={args.seed}), "
        f"total_specs={len(all_specs)}, exhaustive_state_pairs={total_pairs}, "
        f"lean_exact_cnf_matches={lean_exact_checked}/{len(all_specs) if lean_bin else 0}, "
        f"faults_caught_sem={fault_sem_caught}/{len(FAULT_CASES)}, "
        f"faults_caught_lean_diff={fault_lean_caught}/{len(FAULT_CASES) if lean_bin else 0}"
    )
    for line in fault_reports:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
