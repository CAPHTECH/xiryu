"""Mathematical Structural Content Auditor for `.xry` and declarative `.dsl` specifications.

Audits 6 mathematical structural pillars via CaDiCaL + `xiryu-kernel` DRAT proof
certification and iterative explicit-state graph analysis:
  1. `coverage`      — 1-state DRAT guard partition coverage + reachable BFS deadlock detection
  2. `determinism`   — 3-state DRAT intra-action determinism & pairwise conflict / confluent overlap / disjointness
  3. `idempotence`   — 3-state DRAT semilattice idempotence (stutter vs dedup-guarded vs non-idempotent)
  4. `commutativity` — 5-state DRAT diamond commutativity + enablement symmetry (commutes vs diamond-safe vs divergent)
  5. `scc`           — Bounded explicit BFS + iterative (non-recursive) Tarjan SCC & terminal trap analysis
  6. Algebraic obligations (`--conserve`, `--monotone`, `--symmetry`) — 1-step inductive DRAT-certified proofs
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

import bmc_compiler as bc
import declarative_domain as dd
import domain_engine
import domain_tv
from domain_tv import _eval_a
import runner
import rust_bridge


ALL_CHECKS: tuple[str, ...] = (
    "coverage",
    "determinism",
    "idempotence",
    "commutativity",
    "scc",
)
DEFAULT_MAX_STATES = 50_000
MAX_AUTO_COMMUTATIVITY_ACTIONS = 16
MAX_LINEAR_SUM_VALUES = 65_536


class _ProofRejectedError(Exception):
    """Raised immediately whenever `xiryu-kernel` rejects a DRAT proof (exit 4)."""


@dataclass(frozen=True)
class AuditResult:
    status: str  # "PASS" | "FAIL" | "VACUOUS" | "REJECTED"
    exit_code: int  # 0 | 1 | 3 | 4
    lines: tuple[str, ...]


@dataclass(frozen=True)
class _ActionInfo:
    xry_action: bc.Action
    label: str


@dataclass
class _BFSGraph:
    states: list[dict[str, Any]]
    idx_by_key: dict[tuple[Any, ...], int]
    key_names: tuple[str, ...]
    init_nodes: set[int]
    expanded_nodes: set[int]
    adj_all: list[list[int]]
    adj_by_action: dict[str, list[list[int]]]
    truncated: bool

    def reachability_tag(self, state: dict[str, Any]) -> str:
        key = tuple(state[n] for n in self.key_names)
        if key in self.idx_by_key:
            return "reachable"
        if not self.truncated:
            return "unreachable from init"
        return "reachability unknown (BFS truncated)"


# ------------------------------------------------------------------ DRAT Solver & Kernel Gate
def _validate_sat_model(
    stdout: str,
    clauses: list[list[int]],
    num_vars: int,
) -> dict[int, bool]:
    def _bad(why: str) -> runner.SolverError:
        return runner.SolverError(f"CaDiCaL answered SAT without a valid model ({why}); no verdict")

    lines = stdout.splitlines()
    statuses = [ln.strip() for ln in lines if ln.split()[:1] == ["s"]]
    if statuses != ["s SATISFIABLE"]:
        raise _bad(f"status lines {statuses!r}")

    assignment: dict[int, bool] = {}
    terminated = False
    for ln in lines:
        toks = ln.split()
        if toks[:1] != ["v"]:
            continue
        for tok in toks[1:]:
            if terminated:
                raise _bad("literal after the terminating 0")
            try:
                lit = int(tok)
            except ValueError:
                raise _bad(f"malformed literal {tok!r}") from None
            if lit == 0:
                terminated = True
                continue
            var = abs(lit)
            if var > num_vars:
                raise _bad(f"variable {var} out of range 1..{num_vars}")
            if var in assignment:
                opp = " with opposite values" if assignment[var] != (lit > 0) else ""
                raise _bad(f"variable {var} assigned twice{opp}")
            assignment[var] = lit > 0

    if not terminated:
        raise _bad("value lines are not terminated by 0")
    if len(assignment) != num_vars:
        missing = next(v for v in range(1, num_vars + 1) if v not in assignment)
        raise _bad(f"{num_vars - len(assignment)} variables unassigned, e.g. {missing}")
    for idx, clause in enumerate(clauses):
        if not any(assignment[abs(lit)] == (lit > 0) for lit in clause):
            raise _bad(f"model falsifies clause {idx + 1} of {len(clauses)}")
    return assignment


def _active_rust_forge() -> Path | None:
    if _solve_cnf_drat is not _REAL_SOLVE_CNF_DRAT or not runner._forge_hooks_unpatched():
        return None
    return rust_bridge.active_forge_bin()


def _solve_cnf_drat(
    clauses: list[list[int]],
    num_vars: int,
) -> tuple[str, dict[int, bool] | None, str]:
    """Solve `(clauses, num_vars)` with CaDiCaL and certify every UNSAT via `xiryu-kernel`.

    - SAT: parses `v ...` literals and validates every clause in `clauses` (raises `SolverError` exit 2 on bad model).
    - UNSAT: verifies DRAT proof via `[str(runner.KERNEL_BIN), str(cnf_path), str(drat_path)]` exiting 0 with
      a `VERIFIED` or `VERIFIED (UNSAT)` line in stdout (raises `_ProofRejectedError` -> exit 4 otherwise).
    """
    if (forge_bin := _active_rust_forge()) is not None:
        cadical_bin = runner.find_cadical()
        kernel_bin = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
        st_b, res_b = rust_bridge.solve_cnf_batch_rust(
            [(clauses, num_vars)],
            cadical_path=cadical_bin,
            kernel_path=kernel_bin,
            forge_bin_path=forge_bin,
        )
        if st_b == "REJECTED":
            raise _ProofRejectedError(str(res_b))
        row = res_b[0]
        if row is None:
            return "UNSAT", None, ""
        assert isinstance(row, dict)
        return "SAT", row, ""

    dimacs_lines = [f"p cnf {num_vars} {len(clauses)}"]
    for cl in clauses:
        dimacs_lines.append((" ".join(map(str, cl)) + " 0") if cl else "0")
    cnf_bytes = ("\n".join(dimacs_lines) + "\n").encode("ascii")

    cadical_bin = runner.find_cadical()
    kernel_path = runner.KERNEL_BIN
    if not (kernel_path.is_file() and os.access(kernel_path, os.X_OK)):
        raise runner.ToolNotFoundError(
            f"kernel binary not built: {kernel_path} (run `cd xiryu-kernel && cargo build`)"
        )

    with runner._private_dir() as tmp:
        cnf_path = tmp / "problem.cnf"
        drat_path = tmp / "proof.drat"
        cnf_path.write_bytes(cnf_bytes)

        code, out, err = runner._run_tool(
            [cadical_bin, "--no-binary", str(cnf_path), str(drat_path)],
            "CaDiCaL",
            runner.SolverError,
        )
        if code == 10:
            return "SAT", _validate_sat_model(out, clauses, num_vars), ""
        if code != 20:
            msg = runner._last_line(err, out)
            raise runner.SolverError(f"CaDiCaL exited with code {code}" + (f": {msg}" if msg else ""))
        if not drat_path.is_file():
            raise runner.SolverError("CaDiCaL answered UNSAT but wrote no proof file; no verdict")

        try:
            kres = subprocess.run(
                [str(kernel_path), str(cnf_path), str(drat_path)],
                capture_output=True,
                stdin=subprocess.DEVNULL,
            )
        except OSError as e:
            raise runner.ToolError(f"cannot run xiryu-kernel ({kernel_path}): {e.strerror or e}") from e
        try:
            kout = kres.stdout.decode("utf-8")
            kerr = kres.stderr.decode("utf-8")
        except UnicodeDecodeError as e:
            raise runner.ToolError(f"xiryu-kernel wrote non-UTF-8 output (exit code {kres.returncode})") from e

        if kres.returncode == 0:
            if not runner._kernel_confirms_unsat(kout):
                raise _ProofRejectedError("xiryu-kernel exited 0 without VERIFIED confirmation")
            return "UNSAT", None, kout.strip()
        if kres.returncode in (1, 2):
            detail = kerr.strip() or kout.strip() or f"xiryu-kernel rejected DRAT proof (exit {kres.returncode})"
            raise _ProofRejectedError(detail)
        raise runner.ToolError(runner._abnormal("xiryu-kernel", kres.returncode, kerr))


# ------------------------------------------------------------------ Symbolic Multi-Layer CNF Encoder
def _emit_at_most_one(emitter: bc._CNFEmitter, lits: list[int], clauses: list[list[int]]) -> None:
    n = len(lits)
    if n <= 1:
        return
    if n <= 4:
        for i in range(n):
            for j in range(i + 1, n):
                clauses.append([-lits[i], -lits[j]])
        return
    ladder = [emitter.fresh() for _ in range(n - 1)]
    clauses.append([-lits[0], ladder[0]])
    for i in range(1, n - 1):
        clauses.append([-lits[i], ladder[i]])
        clauses.append([-ladder[i - 1], ladder[i]])
        clauses.append([-ladder[i - 1], -lits[i]])
    clauses.append([-ladder[n - 2], -lits[n - 1]])


def _linearize_int_expr(expr: Any) -> tuple[int, dict[str, int]]:
    if isinstance(expr, bc.IntConst):
        return expr.value, {}
    if isinstance(expr, bc.IntVar):
        if expr.is_next:
            raise runner.XiryuError("structure: unexpected `next.` in state integer expression")
        return 0, {expr.name: 1}
    if isinstance(expr, bc.IntBinOp):
        c_l, m_l = _linearize_int_expr(expr.lhs)
        c_r, m_r = _linearize_int_expr(expr.rhs)
        sgn = 1 if expr.op == "+" else -1
        merged = dict(m_l)
        for vname, coeff in m_r.items():
            nv = merged.get(vname, 0) + sgn * coeff
            if nv == 0:
                merged.pop(vname, None)
            else:
                merged[vname] = nv
        return c_l + sgn * c_r, merged
    raise TypeError(f"Unexpected IntExpr: {expr!r}")


def _domain_expr_count(spec: bc.Spec) -> int:
    cnt = 0
    for d in spec.decls:
        if d.kind != "bool":
            n = len(d.values)
            cnt += 1 + (n * (n - 1)) // 2
    return cnt


class _SymbolicBuilder:
    """Multi-state Tseitin CNF encoder reusing `bmc_compiler` variable layout & AST emitter."""

    def __init__(self, spec: bc.Spec, layers: int) -> None:
        self.spec = spec
        self.layers = layers
        self.width = len(spec.atoms)
        self.slot = {atom: i for i, atom in enumerate(spec.atoms)}
        self.decls_by_name = {d.name: d for d in spec.decls}
        self.user_rules = tuple(spec.rules[_domain_expr_count(spec) :])
        self.clauses: list[list[int]] = []

        for t in range(layers):
            for d in spec.decls:
                if d.kind == "bool":
                    continue
                ids = [self.atom_var(t, (d.name, v)) for v in d.values]
                self.clauses.append(ids)
                for i in range(len(ids)):
                    for j in range(i + 1, len(ids)):
                        self.clauses.append([-ids[i], -ids[j]])

        def _lit_id(
            ctx: tuple[
                int | dict[tuple[str, Any], int],
                int | dict[tuple[str, Any], int] | None,
                dict[tuple, tuple] | None,
            ],
            lit: bc.LitNode,
        ) -> int:
            cur_l, nxt_l, amap = ctx
            target_l = nxt_l if lit.is_next else cur_l
            if target_l is None:
                raise runner.XiryuError("structure: unexpected next-state reference in 1-state obligation")
            atom = amap.get(lit.atom, lit.atom) if amap is not None else lit.atom
            vid = target_l[atom] if isinstance(target_l, dict) else self.atom_var(target_l, atom)
            return vid if lit.positive else -vid

        def _act_id(_ctx: Any, _node: Any) -> int:
            raise runner.XiryuError("structure: unexpected action-taken reference in state/step obligation")

        self.emitter = bc._CNFEmitter(layers * self.width + 1, _lit_id, _act_id, self.clauses)

    def atom_var(self, layer: int, atom: tuple[str, Any]) -> int:
        return layer * self.width + self.slot[atom] + 1

    def require_ast(
        self,
        ast: Any,
        cur_layer: int | dict[tuple[str, Any], int],
        next_layer: int | dict[tuple[str, Any], int] | None = None,
        *,
        neg: bool = False,
        atom_map: dict[tuple, tuple] | None = None,
    ) -> None:
        self.emitter.emit_implies([], bc._to_nnf(ast, neg=neg), (cur_layer, next_layer, atom_map))

    def tseitin_ast(
        self,
        ast: Any,
        cur_layer: int | dict[tuple[str, Any], int],
        next_layer: int | dict[tuple[str, Any], int] | None = None,
        *,
        atom_map: dict[tuple, tuple] | None = None,
    ) -> int:
        return self.emitter._tseitin_bool(ast, (cur_layer, next_layer, atom_map))

    def encode_exact_one_tseitin(self, lits: list[int]) -> int:
        if len(lits) == 1:
            return lits[0]
        seen = lits[0]
        overlaps: list[int] = []
        for lit in lits[1:]:
            nxt_seen = self.emitter.fresh()
            self.clauses.append([-seen, nxt_seen])
            self.clauses.append([-lit, nxt_seen])
            self.clauses.append([-nxt_seen, seen, lit])
            ov = self.emitter.fresh()
            self.clauses.append([-ov, seen])
            self.clauses.append([-ov, lit])
            self.clauses.append([-seen, -lit, ov])
            overlaps.append(ov)
            seen = nxt_seen
        terms = [seen, *(-ov for ov in overlaps)]
        z_exact = self.emitter.fresh()
        for t_lit in terms:
            self.clauses.append([-z_exact, t_lit])
        self.clauses.append([z_exact, *(-t_lit for t_lit in terms)])
        return z_exact

    def encode_functional_step(
        self,
        act: bc.Action,
        f_map: dict[tuple[str, Any], Any],
        in_lits: dict[tuple[str, Any], int],
    ) -> tuple[dict[tuple[str, Any], int], int]:
        out_lits: dict[tuple[str, Any], int] = {}
        for atom in self.spec.atoms:
            expr = f_map[atom]
            if isinstance(expr, bc.LitNode) and not expr.is_next:
                base = in_lits[expr.atom]
                out_lits[atom] = base if expr.positive else -base
            else:
                out_lits[atom] = self.tseitin_ast(expr, in_lits)

        ok_terms: list[int] = []
        for d in self.spec.decls:
            if d.kind != "bool":
                ok_terms.append(self.encode_exact_one_tseitin([out_lits[(d.name, v)] for v in d.values]))
        if self.user_rules:
            ok_terms.append(self.tseitin_ast(bc._make_and(tuple(self.user_rules)), out_lits))
        t_ast = bc._make_and(tuple(self.spec.transitions) + (act.guard, act.effect))
        ok_terms.append(self.tseitin_ast(t_ast, in_lits, out_lits))

        if len(ok_terms) == 1:
            return out_lits, ok_terms[0]
        step_ok = self.emitter.fresh()
        for t_lit in ok_terms:
            self.clauses.append([-step_ok, t_lit])
        self.clauses.append([step_ok, *(-t_lit for t_lit in ok_terms)])
        return out_lits, step_ok

    def require_assume(self, layer: int) -> None:
        for rule_ast in self.user_rules:
            self.require_ast(rule_ast, layer)

    def require_action(self, act: bc.Action | None, cur_layer: int, next_layer: int) -> None:
        for tr_ast in self.spec.transitions:
            self.require_ast(tr_ast, cur_layer, next_layer)
        if act is not None:
            self.require_ast(act.guard, cur_layer)
            self.require_ast(act.effect, cur_layer, next_layer)

    def require_full_trans(self, actions: list[_ActionInfo], cur_layer: int, next_layer: int) -> None:
        for tr_ast in self.spec.transitions:
            self.require_ast(tr_ast, cur_layer, next_layer)
        if actions:
            disj = bc._make_or(tuple(bc.AndNode((ai.xry_action.guard, ai.xry_action.effect)) for ai in actions))
            self.require_ast(disj, cur_layer, next_layer)

    def require_state_neq(self, layer_a: int, layer_b: int) -> None:
        diffs: list[int] = []
        for d in self.spec.decls:
            if d.kind == "bool":
                va = self.atom_var(layer_a, (d.name, None))
                vb = self.atom_var(layer_b, (d.name, None))
                dv = self.emitter.fresh()
                diffs.append(dv)
                self.clauses.append([-dv, va, vb])
                self.clauses.append([-dv, -va, -vb])
            else:
                dv = self.emitter.fresh()
                diffs.append(dv)
                for val in d.values:
                    va = self.atom_var(layer_a, (d.name, val))
                    vb = self.atom_var(layer_b, (d.name, val))
                    self.clauses.append([-dv, -va, -vb])
        self.clauses.append(diffs)

    def encode_linear_int(self, const_val: int, coeffs: dict[str, int], layer: int) -> dict[int, int]:
        terms = [(vn, c) for vn, c in coeffs.items() if c != 0]
        if not terms:
            z_const = self.emitter.fresh()
            self.clauses.append([z_const])
            return {const_val: z_const}

        first_var, first_coeff = terms[0]
        first_decl = self.decls_by_name[first_var]
        cur_map = {
            const_val + first_coeff * int(val): self.atom_var(layer, (first_var, val))
            for val in first_decl.values
        }

        for vname, coeff in terms[1:]:
            decl = self.decls_by_name[vname]
            next_vals = sorted({sv + coeff * int(val) for sv in cur_map for val in decl.values})
            if len(next_vals) > MAX_LINEAR_SUM_VALUES:
                raise bc.XryLimitError(
                    f"linear integer expression range spans {len(next_vals)} values (> {MAX_LINEAR_SUM_VALUES})"
                )
            next_map = {nv: self.emitter.fresh() for nv in next_vals}
            for sv, s_lit in cur_map.items():
                for val in decl.values:
                    v_lit = self.atom_var(layer, (vname, val))
                    self.clauses.append([-s_lit, -v_lit, next_map[sv + coeff * int(val)]])
            _emit_at_most_one(self.emitter, [next_map[nv] for nv in next_vals], self.clauses)
            cur_map = next_map
        return cur_map

    def solve(self) -> tuple[str, list[dict[str, Any]] | None]:
        num_vars = self.emitter.next_id - 1
        status, assignment, _ = _solve_cnf_drat(self.clauses, num_vars)
        return self._decode_result(status, assignment)

    def _decode_result(
        self,
        status: str,
        assignment: dict[int, bool] | None,
    ) -> tuple[str, list[dict[str, Any]] | None]:
        if status == "UNSAT":
            return "UNSAT", None
        assert assignment is not None
        compiled = bc.CompiledCNF(
            steps=self.layers - 1,
            decls=self.spec.decls,
            atoms=self.spec.atoms,
            num_vars=self.emitter.next_id - 1,
            clauses=self.clauses,
        )
        try:
            states = [compiled.decode_state(assignment, t) for t in range(self.layers)]
        except ValueError as e:
            raise runner.SolverError(f"CaDiCaL model cannot be decoded ({e}); no verdict") from e
        return "SAT", states


_REAL_SOLVE_CNF_DRAT = _solve_cnf_drat


def _solve_builders_batch(
    builders: list[_SymbolicBuilder],
) -> list[tuple[str, list[dict[str, Any]] | None]]:
    if not builders:
        return []
    if (forge_bin := _active_rust_forge()) is not None:
        cadical_bin = runner.find_cadical()
        kernel_bin = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
        problems = [(b.clauses, b.emitter.next_id - 1) for b in builders]
        status, rows = rust_bridge.solve_cnf_batch_rust(
            problems,
            cadical_path=cadical_bin,
            kernel_path=kernel_bin,
            forge_bin_path=forge_bin,
        )
        if status == "REJECTED":
            raise _ProofRejectedError(str(rows))
        out: list[tuple[str, list[dict[str, Any]] | None]] = []
        for b, row in zip(builders, rows):
            if row is None:
                out.append(("UNSAT", None))
            else:
                assert isinstance(row, dict)
                out.append(b._decode_result("SAT", row))
        return out
    return [b.solve() for b in builders]


# ------------------------------------------------------------------ Spec Loading, Expressions & Formatting
def _decl_display_name(vd: dd.VarDecl) -> str:
    if not vd.is_internal:
        return vd.domain_name
    if (m := re.fullmatch(r"pl_(\d+)_(.+)", vd.xry_name)) is not None:
        plen = int(m.group(1))
        rest = m.group(2)
        pname = rest[:plen]
        idx_s, fname = rest[plen + 2 :].split("__", 1)
        return f"{pname}[{idx_s}].{fname}"
    if (m := re.fullmatch(r"q_(\d+)_(.+)", vd.xry_name)) is not None:
        qlen = int(m.group(1))
        rest = m.group(2)
        qname = rest[:qlen]
        tail = rest[qlen + 2 :]
        if tail == "len":
            return f"{qname}.len"
        if tail.startswith("slot_"):
            return f"{qname}[{tail[5:]}]"
    if (m := re.fullmatch(r"b_(\d+)_(.+)", vd.xry_name)) is not None:
        blen = int(m.group(1))
        rest = m.group(2)
        bname = rest[:blen]
        tail = rest[blen + 2 :]
        if tail == "len":
            return f"{bname}.len"
        if tail.startswith("cnt_"):
            return f"{bname}.count({tail[4:]})"
    return vd.domain_name


# How witness states are shown: by the declarative spec's names, or (a `.xry` spec) by the
# spec's internal -> public name table (Issue #119; empty without maps).
_Display = dd.DeclarativeSpec | dict[str, str] | None


def _format_state_dict(state: dict[str, Any], decl_spec: _Display) -> dict[str, Any]:
    if decl_spec is None:
        return dict(state)
    if isinstance(decl_spec, dict):
        return {decl_spec.get(k, k): v for k, v in state.items()}
    out: dict[str, Any] = {}
    for vd in decl_spec.decls:
        disp = _decl_display_name(vd)
        raw_val = state[vd.xry_name]
        if vd.kind in ("state", "enum", "record"):
            rev = {str(xv): str(dv) for dv, xv in zip(vd.values, vd.xry_values)}
            out[disp] = rev.get(str(raw_val), raw_val)
        else:
            out[disp] = raw_val
    return out


def _fmt_state(state: dict[str, Any], decl_spec: _Display) -> str:
    return domain_tv.printable(json.dumps(_format_state_dict(state, decl_spec), sort_keys=True))


def _reconstruct_containers(
    spec: dd.DeclarativeSpec,
) -> tuple[dict[str, dd.PoolDef], dict[str, dd.QueueDef], dict[str, dd.BagDef]]:
    pool_sizes: dict[str, int] = {}
    pool_fields: dict[str, list[dd.PoolFieldDef]] = {}
    q_caps: dict[str, int] = {}
    q_items: dict[str, tuple[str, ...]] = {}
    b_caps: dict[str, int] = {}
    b_items: dict[str, list[str]] = {}

    for vd in spec.decls:
        if not vd.is_internal:
            continue
        if (m := re.fullmatch(r"pl_(\d+)_(.+)", vd.xry_name)) is not None:
            plen = int(m.group(1))
            rest = m.group(2)
            pname = rest[:plen]
            idx_s, fname = rest[plen + 2 :].split("__", 1)
            idx = int(idx_s)
            pool_sizes[pname] = max(pool_sizes.get(pname, 0), idx + 1)
            if idx == 0:
                if vd.kind in ("flag", "var"):
                    pf = dd.PoolFieldDef(fname, "bool")
                elif vd.kind == "enum":
                    pf = dd.PoolFieldDef(fname, "enum", vd.values)
                else:
                    pf = dd.PoolFieldDef(fname, "int", (vd.values[0], vd.values[-1]))
                pool_fields.setdefault(pname, []).append(pf)
        elif (m := re.fullmatch(r"q_(\d+)_(.+)", vd.xry_name)) is not None:
            qlen = int(m.group(1))
            rest = m.group(2)
            qname = rest[:qlen]
            tail = rest[qlen + 2 :]
            if tail == "len":
                q_caps[qname] = int(vd.values[-1])
            elif tail == "slot_0":
                q_items[qname] = tuple(str(x) for x in vd.values[1:])
        elif (m := re.fullmatch(r"b_(\d+)_(.+)", vd.xry_name)) is not None:
            blen = int(m.group(1))
            rest = m.group(2)
            bname = rest[:blen]
            tail = rest[blen + 2 :]
            if tail == "len":
                b_caps[bname] = int(vd.values[-1])
            elif tail.startswith("cnt_"):
                b_items.setdefault(bname, []).append(tail[4:])

    pools = {
        pname: dd.PoolDef(pname, sz, tuple(pool_fields[pname]), {pf.name: pf for pf in pool_fields[pname]})
        for pname, sz in pool_sizes.items()
    }
    queues = {qname: dd.QueueDef(qname, cap, q_items.get(qname, ())) for qname, cap in q_caps.items()}
    bags = {bname: dd.BagDef(bname, cap, tuple(b_items.get(bname, ()))) for bname, cap in b_caps.items()}
    return pools, queues, bags


def _make_domain_parser(
    expr_str: str,
    decl_spec: dd.DeclarativeSpec,
    containers: tuple[dict[str, dd.PoolDef], dict[str, dd.QueueDef], dict[str, dd.BagDef]],
    where: str,
) -> dd._ExprParser:
    pools, queues, bags = containers
    return dd._ExprParser(
        expr_str,
        decl_spec.decl_by_domain,
        allow_next=False,
        allow_actor=False,
        states=set(decl_spec.states),
        roles=set(decl_spec.roles),
        users=set(decl_spec.users),
        records=set(decl_spec.records),
        transition_map=None,
        action_xry_names=set(),
        ln=None,
        fn=None,
        where=where,
        pools=pools,
        queues=queues,
        bags=bags,
        pools_enabled=bool(decl_spec.schema.features.get("pools")),
        queues_enabled=bool(decl_spec.schema.features.get("queues")),
        bags_enabled=bool(decl_spec.schema.features.get("bags")),
        expr_macros=decl_spec.schema.expr_macros,
    )


def _xry_cli_expr(raw: str, spec: bc.Spec, where: str, parse: Any) -> Any:
    """Parse a `.xry` CLI expression (Issue #119): map cells are written `m[k]`; an internal name
    (`@0.1`) is refused as written, and parser messages name map cells publicly."""
    if not spec.public_names:
        return parse()
    internal = bc._INTERNAL_NAME_RE.search(raw)
    if internal is not None:
        raise bc.XrySpecError(
            f"{where}: {internal.group(0)!r} is an internal name and cannot be written in an expression; "
            "write a map cell as `m[key]`"
        )
    try:
        return parse()
    except bc.XrySpecError as e:
        raise type(e)(bc.publicize_text(str(e), spec.public_names)) from None


def _cli_decls(spec: bc.Spec) -> dict[str, bc.Decl]:
    """The declarations of `spec` with its maps, so `m[k]` resolves in a CLI expression."""
    table = bc._DeclTable({mi.name: mi for mi in spec.maps})
    table.update((d.name, d) for d in spec.decls)
    return table


def _parse_bool_cli_expr(
    expr_str: str,
    spec: bc.Spec,
    decl_spec: dd.DeclarativeSpec | None,
    containers: tuple[dict[str, dd.PoolDef], dict[str, dd.QueueDef], dict[str, dd.BagDef]] | None,
    where: str,
) -> Any:
    raw = expr_str.strip()
    if not raw:
        raise bc.XrySpecError(f"{where}: empty expression")
    decls_map = _cli_decls(spec)
    if decl_spec is not None:
        assert containers is not None
        ep = _make_domain_parser(raw, decl_spec, containers, where)
        dom_ast, _ = ep.parse_full()
        if any(isinstance(n, dd.UnchangedExpr) for n in _walk_domain_bool(dom_ast)):
            raise bc.XrySpecError(f"{where}: `unchanged(...)` is not allowed in {where}")
        xry_str = dd._expr_to_xry(dom_ast, decl_spec)
        return bc._parse_expr(xry_str, decls_map, False, where, 1, None, allow_havoc=False)
    return _xry_cli_expr(
        raw, spec, where, lambda: bc._parse_expr(raw, decls_map, False, where, 1, None, allow_havoc=False)
    )


def _walk_domain_bool(node: dd.BoolExpr):
    yield node
    if isinstance(node, dd.BNot):
        yield from _walk_domain_bool(node.sub)
    elif isinstance(node, (dd.BAnd, dd.BOr)):
        for ch in node.items:
            yield from _walk_domain_bool(ch)
    elif isinstance(node, (dd.BImp, dd.BIff)):
        yield from _walk_domain_bool(node.lhs)
        yield from _walk_domain_bool(node.rhs)


def _parse_int_cli_expr(
    expr_str: str,
    spec: bc.Spec,
    decl_spec: dd.DeclarativeSpec | None,
    containers: tuple[dict[str, dd.PoolDef], dict[str, dd.QueueDef], dict[str, dd.BagDef]] | None,
    where: str,
) -> Any:
    raw = expr_str.strip()
    if not raw:
        raise bc.XrySpecError(f"{where}: empty integer expression")
    decls_map = _cli_decls(spec)
    if decl_spec is not None:
        assert containers is not None
        ep = _make_domain_parser(raw, decl_spec, containers, where)
        if not ep.toks:
            raise ep._err("empty integer expression")
        int_ast = ep._parse_int_expr()
        if ep.pos != len(ep.toks):
            raise ep._err(f"unexpected trailing token {ep.toks[ep.pos].text!r} in integer expression {raw!r}")
        raw = dd._int_to_xry(int_ast, decl_spec.decl_by_domain)

    def parse() -> Any:
        toks = bc._tokenize_expr(raw, 1, None)
        if not toks:
            raise bc.XrySpecError(f"{where}: empty integer expression")
        if any(t.endswith("]") for t in toks):
            toks = bc._resolve_map_tokens(toks, decls_map, decls_map.maps, {}, 1, None)
        parser = bc._ExprParser(toks, decls_map, False, where, 1, None, allow_havoc=False, maps=decls_map.maps)
        node = parser.parse_int_expr()
        if parser.peek() is not None:
            raise bc.XrySpecError(
                f"{where}: unexpected trailing token {parser.peek()!r} in integer expression {expr_str!r}"
            )
        return node

    return parse() if decl_spec is not None else _xry_cli_expr(raw, spec, where, parse)


def _parse_monotone_cli_expr(
    expr_str: str,
    spec: bc.Spec,
    decl_spec: dd.DeclarativeSpec | None,
    containers: tuple[dict[str, dd.PoolDef], dict[str, dd.QueueDef], dict[str, dd.BagDef]] | None,
) -> tuple[str, Any]:
    raw = expr_str.strip()
    if not raw:
        raise bc.XrySpecError("--monotone: empty expression")
    # A `.xry` spec with maps decides from the expression's tokens (Issue #119): a map key or cell
    # name may contain `next` (`m[next_key]`) and `-` (`m[-1]`), and the messages name cells
    # publicly. Other specs keep the message / text tests of c445bb9.
    toks = _cli_tokens(raw) if decl_spec is None and spec.public_names else None
    int_err: bc.XrySpecError | None = None
    try:
        int_node = _parse_int_cli_expr(raw, spec, decl_spec, containers, "--monotone")
        return "int", int_node
    except bc.XryLimitError:
        raise
    except bc.XrySpecError as e:
        if any(t.startswith("next.") for t in toks) if toks is not None else "next" in str(e):
            raise
        int_err = e

    try:
        bool_node = _parse_bool_cli_expr(raw, spec, decl_spec, containers, "--monotone")
        return "bool", bool_node
    except bc.XrySpecError:
        arith = (any(t in ("+", "-") for t in toks) if toks is not None
                 else any(op in raw for op in ("+", "-")))
        if int_err is not None and arith:
            raise int_err
        raise


def _cli_tokens(raw: str) -> list[str]:
    """The tokens of a `.xry` CLI expression; none when it does not tokenize (both parses then
    report the tokenizer's error)."""
    try:
        return bc._tokenize_expr(raw, 1, None)
    except bc.XrySpecError:
        return []


def _canonical_ref_key(text: str) -> str:
    return re.sub(r"\[\s*(-?\d+)\s*\]", r"[\1]", text.strip())


def _split_top_level(raw: str) -> list[str] | None:
    """Split `raw` on the commas outside `(...)` / `[...]`, so `lock(alice)` and `m[k]` stay whole
    (Issue #119). Without brackets this is `raw.split(",")`. None when the brackets are unbalanced."""
    parts: list[str] = []
    open_stack: list[str] = []
    start = 0
    for i, ch in enumerate(raw):
        if ch in "([":
            open_stack.append(")" if ch == "(" else "]")
        elif ch in ")]":
            if not open_stack or open_stack.pop() != ch:
                return None
        elif ch == "," and not open_stack:
            parts.append(raw[start:i])
            start = i + 1
    if open_stack:
        return None
    parts.append(raw[start:])
    return parts


def _parse_symmetry_cli_spec(
    sym_str: str,
    spec: bc.Spec,
    decl_spec: dd.DeclarativeSpec | None,
    containers: tuple[dict[str, dd.PoolDef], dict[str, dd.QueueDef], dict[str, dd.BagDef]] | None,
) -> tuple[dict[tuple[str, Any], tuple[str, Any]], dict[str, str]]:
    raw = sym_str.strip()
    if not raw:
        raise runner.XiryuError("--symmetry requires at least one `v:w` variable pair")

    decls_by_xry = {d.name: d for d in spec.decls}
    # Map lookup key -> (bc.Decl, semantic_kind_tag)
    var_lookup: dict[str, tuple[bc.Decl, str]] = {}
    pools: dict[str, dd.PoolDef] = {}
    if decl_spec is not None:
        assert containers is not None
        pools = containers[0]
        for vd in decl_spec.decls:
            disp = _canonical_ref_key(_decl_display_name(vd))
            bdecl = decls_by_xry[vd.xry_name]
            if vd.kind in ("flag", "var"):
                sem_tag = "bool"
            elif vd.kind in ("counter", "int"):
                sem_tag = "int"
            else:
                sem_tag = vd.kind  # keep "enum", "record", "state" distinct
            var_lookup[disp] = (bdecl, sem_tag)
            if not vd.is_internal:
                var_lookup[vd.domain_name] = (bdecl, sem_tag)
    else:
        # Entry (Issue #119): a map cell is named by its public name `m[k]`; its internal name
        # (`@0.1`) is not a name of the spec.
        for d in spec.decls:
            var_lookup[bc.public_name(spec, d.name)] = (d, d.kind)

    pool_slot_re = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\[\s*(-?\d+)\s*\]$")
    resolved_pairs: list[tuple[bc.Decl, bc.Decl]] = []
    seen_xry_vars: set[str] = set()

    split = _split_top_level(raw)
    if split is None:
        raise runner.XiryuError(f"invalid --symmetry spec {sym_str!r}: unbalanced brackets")
    parts = [p.strip() for p in split]
    if any(not p for p in parts):
        raise runner.XiryuError(f"invalid --symmetry spec {sym_str!r}: empty pair entry")

    for part in parts:
        if part.count(":") != 1:
            raise runner.XiryuError(f"invalid --symmetry pair {part!r}: expected `v:w`")
        lhs_raw, rhs_raw = (_canonical_ref_key(s) for s in part.split(":", 1))
        if not lhs_raw or not rhs_raw:
            raise runner.XiryuError(f"invalid --symmetry pair {part!r}: expected non-empty `v:w`")

        # Whole pool-slot shorthand `pool[i]:pool[j]` when `--domain` has pools
        m_l = pool_slot_re.fullmatch(lhs_raw)
        m_r = pool_slot_re.fullmatch(rhs_raw)
        if decl_spec is not None and m_l is not None and m_r is not None and m_l.group(1) in pools:
            pname_l, idx_l = m_l.group(1), int(m_l.group(2))
            pname_r, idx_r = m_r.group(1), int(m_r.group(2))
            if pname_r not in pools or pname_l != pname_r:
                raise runner.XiryuError(
                    f"--symmetry pool slot pair {part!r} must reference the same declared pool"
                )
            pool = pools[pname_l]
            if not (0 <= idx_l < pool.size) or not (0 <= idx_r < pool.size):
                raise runner.XiryuError(
                    f"--symmetry pool index out of range 0..{pool.size - 1} in {part!r}"
                )
            if idx_l == idx_r:
                raise runner.XiryuError(f"--symmetry requires distinct variables (`v != w`), got {part!r}")
            for pf in pool.fields:
                k_l = f"{pname_l}[{idx_l}].{pf.name}"
                k_r = f"{pname_r}[{idx_r}].{pf.name}"
                d_l, _ = var_lookup[k_l]
                d_r, _ = var_lookup[k_r]
                if d_l.name in seen_xry_vars or d_r.name in seen_xry_vars:
                    raise runner.XiryuError(
                        f"--symmetry variables must be pairwise disjoint (involution), duplicate in {sym_str!r}"
                    )
                seen_xry_vars.add(d_l.name)
                seen_xry_vars.add(d_r.name)
                resolved_pairs.append((d_l, d_r))
            continue

        if lhs_raw not in var_lookup:
            raise runner.XiryuError(f"--symmetry: unknown state variable {lhs_raw!r}")
        if rhs_raw not in var_lookup:
            raise runner.XiryuError(f"--symmetry: unknown state variable {rhs_raw!r}")
        d_l, tag_l = var_lookup[lhs_raw]
        d_r, tag_r = var_lookup[rhs_raw]
        if d_l.name == d_r.name:
            raise runner.XiryuError(f"--symmetry requires distinct variables (`v != w`), got {part!r}")
        if d_l.name in seen_xry_vars or d_r.name in seen_xry_vars:
            raise runner.XiryuError(
                f"--symmetry variables must be pairwise disjoint (involution), duplicate in {sym_str!r}"
            )
        if tag_l != tag_r or d_l.kind != d_r.kind or set(d_l.values) != set(d_r.values):
            raise runner.XiryuError(
                f"--symmetry pair {part!r} has incompatible kinds/domains ({lhs_raw!r} vs {rhs_raw!r})"
            )
        seen_xry_vars.add(d_l.name)
        seen_xry_vars.add(d_r.name)
        resolved_pairs.append((d_l, d_r))

    atom_map: dict[tuple[str, Any], tuple[str, Any]] = {}
    var_swap: dict[str, str] = {}
    for d_l, d_r in resolved_pairs:
        var_swap[d_l.name] = d_r.name
        var_swap[d_r.name] = d_l.name
        if d_l.kind == "bool":
            atom_map[(d_l.name, None)] = (d_r.name, None)
            atom_map[(d_r.name, None)] = (d_l.name, None)
        else:
            for val in d_l.values:
                atom_map[(d_l.name, val)] = (d_r.name, val)
                atom_map[(d_r.name, val)] = (d_l.name, val)
    return atom_map, var_swap


def _permute_state(state: dict[str, Any], var_swap: dict[str, str]) -> dict[str, Any]:
    return {k: state[var_swap.get(k, k)] for k in state}


def _load_spec_input(
    spec_path: Path,
    domain: str | None,
) -> tuple[bc.Spec, dd.DeclarativeSpec | None, list[_ActionInfo]]:
    base_dir, inc_name = runner.include_base(spec_path)
    src_label = inc_name if inc_name is not None else str(spec_path)

    if domain is None:
        text = runner._read_input(spec_path)
        parsed = runner._parse(text, base_dir=base_dir, source_name=src_label)
        act_infos = [_ActionInfo(a, bc.public_name(parsed, a.name)) for a in parsed.actions]
        return parsed, None, act_infos

    if any((ord(c) < 32 and c not in "\t\n\r") or ord(c) == 127 for c in domain):
        raise runner.XiryuError("`structure --domain` must not contain control characters")

    schema_path = dd.is_declarative_domain(domain)
    if schema_path is not None:
        text = runner._read_input(spec_path)
        schema = dd.load_declarative_schema(schema_path)
        decl_spec = dd.parse_declarative_spec(schema, text, base_dir=base_dir, source_name=src_label)
        xry_text = dd.emit_xry(decl_spec)
        parsed_xry = bc.parse_spec(xry_text, source_name=src_label)
        sem_obj = dd.build_semantics(decl_spec)
        sem_b = domain_tv.parse_semantics(sem_obj)
        tv = domain_tv.validate_translation(sem_b, parsed_xry)
        if any(ob.status == "REJECTED" for ob in tv.obligations):
            raise _ProofRejectedError(tv.reason)
        if tv.status == domain_tv.TV_FAIL:
            raise domain_engine.DomainMismatchError(
                f"DOMAIN MISMATCH: 1-step translation validation failed on {spec_path} "
                f"(declarative domain '{schema.name}'): {tv.reason}"
            )
        if tv.status != domain_tv.TV_PASS:
            raise runner.XiryuError(f"translation validation did not complete on {spec_path}: {tv.reason}")

        xry_act_map = {a.name: a for a in parsed_xry.actions}
        act_infos = [
            _ActionInfo(xry_act_map[da.xry_name], da.label)
            for da in decl_spec.actions
            if not da.is_stutter
        ]
        return parsed_xry, decl_spec, act_infos

    # Accepted Python DSFL under `domains/<name>/translator.py` (with full live/cached acceptance gate + DRAT TV)
    if (
        domain_engine.DOMAIN_NAME_RE.fullmatch(domain)
        and (domain_engine.DOMAINS_DIR / domain / "translator.py").is_file()
        and not (domain_engine.DOMAINS_DIR / domain / "domain.toml").is_file()
    ):
        xry_text, tv, tv_required = domain_engine.translate_domain_spec_gated(domain, spec_path)
        if any(ob.status == "REJECTED" for ob in tv.obligations):
            raise _ProofRejectedError(tv.reason)
        if tv.status == domain_tv.TV_FAIL:
            raise domain_engine.DomainMismatchError(
                f"DOMAIN MISMATCH: 1-step translation validation failed on {spec_path} "
                f"(domain '{domain}'): {tv.reason}"
            )
        if tv_required and tv.status == domain_tv.TV_NOT_APPLICABLE:
            raise domain_engine.DomainMismatchError(
                f"DOMAIN MISMATCH: translation validation is required for domain '{domain}' (domain.json) "
                f"but is not applicable on {spec_path} ({tv.reason})"
            )
        if tv.status == domain_tv.TV_ERROR or (tv_required and tv.status != domain_tv.TV_PASS):
            raise runner.XiryuError(
                f"domain '{domain}': translation validation did not complete on {spec_path}: {tv.reason}"
            )
        # A translator output with a `map` / `set` line is refused by `translate_domain_spec_gated`
        # (DOMAIN_MAPS_UNSUPPORTED); one that reaches a map through an `include` is audited like `.xry`.
        parsed = runner._parse(xry_text, base_dir=base_dir, source_name=src_label)
        act_infos = [_ActionInfo(a, bc.public_name(parsed, a.name)) for a in parsed.actions]
        return parsed, None, act_infos

    raise runner.XiryuError(
        f"unknown domain {domain!r}; `structure --domain` expects a declarative .toml DSFL "
        "or an accepted Python DSFL under domains/<name>/"
    )


def _resolve_action_filter(
    raw_actions_arg: list[str] | None,
    user_actions: list[_ActionInfo],
    decl_spec: dd.DeclarativeSpec | None,
    public_names: dict[str, str],
) -> list[_ActionInfo]:
    if not raw_actions_arg:
        return list(user_actions)
    requested: list[str] = []
    for entry in raw_actions_arg:
        split = _split_top_level(entry)
        if split is None:
            raise runner.XiryuError(f"invalid --actions entry {entry!r}: unbalanced brackets")
        parts = [p.strip() for p in split]
        if any(not p for p in parts):
            raise runner.XiryuError(f"invalid --actions entry {entry!r}: action names must be non-empty")
        requested.extend(parts)

    if not user_actions:
        raise runner.XiryuError(f"unknown action {requested[0]!r} in --actions (spec has no named actions)")

    # Entry (Issue #119): an indexed-action instance is named `lock(alice)`, converted here once to
    # its internal name; the internal name itself (`@a0.0`) is not a name of the spec.
    to_internal = {pub: name for name, pub in public_names.items()}
    selected: list[_ActionInfo] = []
    seen_xry: set[str] = set()
    for req in requested:
        matches: list[_ActionInfo] = []
        name = None if req in public_names else to_internal.get(req, req)
        for ai in user_actions:
            if decl_spec is None:
                if ai.xry_action.name == name:
                    matches.append(ai)
            elif ai.label == req or ai.xry_action.name == req:
                matches.append(ai)
            elif decl_spec is not None and (
                ai.label.startswith(f"{req} by ")
                or ai.label.startswith(f"{req}__")
            ):
                matches.append(ai)
        if not matches:
            avail = ", ".join(ai.label for ai in user_actions[:12])
            raise runner.XiryuError(f"unknown action {req!r} in --actions (declared: {avail})")
        for m in matches:
            if m.xry_action.name not in seen_xry:
                seen_xry.add(m.xry_action.name)
                selected.append(m)
    return selected


# ------------------------------------------------------------------ Explicit BFS & Iterative Tarjan SCC
def _ast_to_side_b(node: Any, *, shift_cur_to_next: bool = False) -> tuple[Any, ...]:
    if isinstance(node, bc.BoolConst):
        return ("const", node.value)
    if isinstance(node, bc.LitNode):
        is_nxt = True if shift_cur_to_next else node.is_next
        layer = "next" if is_nxt else "cur"
        name, val = node.atom
        if val is None:
            return (layer, name, node.positive)
        atom_b = (layer, name, val)
        return atom_b if node.positive else ("not", atom_b)
    if isinstance(node, bc.NotNode):
        return ("not", _ast_to_side_b(node.sub, shift_cur_to_next=shift_cur_to_next))
    if isinstance(node, bc.AndNode):
        return ("and", tuple(_ast_to_side_b(x, shift_cur_to_next=shift_cur_to_next) for x in node.items))
    if isinstance(node, bc.OrNode):
        return ("or", tuple(_ast_to_side_b(x, shift_cur_to_next=shift_cur_to_next) for x in node.items))
    if isinstance(node, bc.ImpNode):
        return (
            "or",
            (
                ("not", _ast_to_side_b(node.lhs, shift_cur_to_next=shift_cur_to_next)),
                _ast_to_side_b(node.rhs, shift_cur_to_next=shift_cur_to_next),
            ),
        )
    if isinstance(node, bc.IffNode):
        lhs_b = _ast_to_side_b(node.lhs, shift_cur_to_next=shift_cur_to_next)
        rhs_b = _ast_to_side_b(node.rhs, shift_cur_to_next=shift_cur_to_next)
        eq_b = ("or", (("and", (lhs_b, rhs_b)), ("and", (("not", lhs_b), ("not", rhs_b)))))
        return ("not", eq_b) if node.negated else eq_b
    raise TypeError(f"Unexpected AST node in BFS converter: {node!r}")


def _eval_ast(node: Any, s0: dict[str, Any], s1: dict[str, Any] | None = None) -> bool:
    return _eval_a(node, s0, s1)


def _holds_all(exprs: Any, s0: dict[str, Any], s1: dict[str, Any] | None = None) -> bool:
    return all(_eval_ast(e, s0, s1) for e in exprs)


def _step_holds(spec: bc.Spec, act: bc.Action | None, s0: dict[str, Any], s1: dict[str, Any]) -> bool:
    if not _holds_all(spec.transitions, s0, s1):
        return False
    if act is None:
        return True
    return _eval_ast(act.guard, s0) and _eval_ast(act.effect, s0, s1)


def _build_bfs_semantics(
    spec: bc.Spec,
    user_actions: list[_ActionInfo],
    has_declared_actions: bool,
) -> tuple[domain_tv.BSemantics, list[domain_tv.BTransition]]:
    bvars = tuple(
        domain_tv.BVar(
            name=d.name,
            kind=d.kind,
            values=(True, False) if d.kind == "bool" else tuple(d.values),
            label=d.name,
            value_labels={},
        )
        for d in spec.decls
    )
    user_rules = spec.rules[_domain_expr_count(spec) :]
    init_b = domain_tv._fold(_ast_to_side_b(bc._make_and(tuple(spec.inits))))
    assume_cur_b = domain_tv._fold(_ast_to_side_b(bc._make_and(tuple(user_rules))))
    assume_nxt_b = domain_tv._fold(_ast_to_side_b(bc._make_and(tuple(user_rules)), shift_cur_to_next=True))
    trans_base_b = _ast_to_side_b(bc._make_and(tuple(spec.transitions)))

    b_transitions: list[domain_tv.BTransition] = []
    if has_declared_actions:
        for ai in user_actions:
            act_rel = domain_tv._fold(
                (
                    "and",
                    (
                        trans_base_b,
                        _ast_to_side_b(ai.xry_action.guard),
                        _ast_to_side_b(ai.xry_action.effect),
                        assume_nxt_b,
                    ),
                )
            )
            b_transitions.append(domain_tv.BTransition(ai.xry_action.name, ai.label, act_rel))
    else:
        raw_rel = domain_tv._fold(("and", (trans_base_b, assume_nxt_b)))
        b_transitions.append(domain_tv.BTransition("__trans", "trans", raw_rel))

    sem = domain_tv.BSemantics(
        horizon=0,
        vars=bvars,
        var_by_name={v.name: v for v in bvars},
        init=init_b,
        assume=assume_cur_b,
        transitions=tuple(b_transitions),
        bad=("const", False),
    )
    return sem, b_transitions


def _explore_bfs_graph(
    spec: bc.Spec,
    user_actions: list[_ActionInfo],
    has_declared_actions: bool,
    max_states: int,
    fallback_init_state: dict[str, Any],
) -> _BFSGraph:
    """Bounded explicit-state BFS from `Init ∧ Assume` up to `max_states`."""
    if not spec.decls:
        st0: dict[str, Any] = {}
        adj_all: list[list[int]] = [[]]
        adj_by_act: dict[str, list[list[int]]] = {ai.xry_action.name: [[]] for ai in user_actions}
        if has_declared_actions:
            for ai in user_actions:
                if _step_holds(spec, ai.xry_action, st0, st0):
                    adj_by_act[ai.xry_action.name][0].append(0)
                    if not adj_all[0]:
                        adj_all[0].append(0)
        else:
            if _step_holds(spec, None, st0, st0):
                adj_all[0].append(0)
        return _BFSGraph([st0], {(): 0}, (), {0}, {0}, adj_all, adj_by_act, False)

    sem, b_transitions = _build_bfs_semantics(spec, user_actions, has_declared_actions)

    key_names = tuple(v.name for v in sem.vars)
    states: list[dict[str, Any]] = []
    idx_by_key: dict[tuple[Any, ...], int] = {}
    init_nodes: set[int] = set()
    expanded_nodes: set[int] = set()
    adj_all: list[list[int]] = []
    adj_by_action: dict[str, list[list[int]]] = {ai.xry_action.name: [] for ai in user_actions}
    truncated = False

    def _add_state(st: dict[str, Any]) -> int | None:
        nonlocal truncated
        k = tuple(st[n] for n in key_names)
        existing = idx_by_key.get(k)
        if existing is not None:
            return existing
        if len(states) >= max_states:
            truncated = True
            return None
        idx = len(states)
        idx_by_key[k] = idx
        states.append(st)
        adj_all.append([])
        for lst in adj_by_action.values():
            lst.append([])
        return idx

    init_formula = domain_tv._fold(("and", (sem.init, sem.assume)))
    try:
        init_models = domain_tv._models(sem, init_formula, "cur", max_states)
    except domain_tv.ExploreBudget:
        idx0 = _add_state(fallback_init_state)
        if idx0 is not None:
            init_nodes.add(idx0)
        truncated = True
        return _BFSGraph(states, idx_by_key, key_names, init_nodes, expanded_nodes, adj_all, adj_by_action, truncated)

    queue: list[int] = []
    for st in init_models:
        idx = _add_state(st)
        if idx is None:
            break
        if idx not in init_nodes:
            init_nodes.add(idx)
            queue.append(idx)

    qpos = 0
    while qpos < len(queue) and not truncated:
        u = queue[qpos]
        qpos += 1
        st_u = states[u]
        seen_all_u: set[int] = set()
        for bt in b_transitions:
            sub_rel = domain_tv._subst(bt.rel, "cur", st_u)
            try:
                succ_models = domain_tv._models(sem, sub_rel, "next", max_states)
            except domain_tv.ExploreBudget:
                truncated = True
                break
            seen_act_u: set[int] = set()
            for st_v in succ_models:
                v = _add_state(st_v)
                if v is None:
                    break
                if has_declared_actions and v not in seen_act_u:
                    seen_act_u.add(v)
                    adj_by_action[bt.name][u].append(v)
                if v not in seen_all_u:
                    seen_all_u.add(v)
                    adj_all[u].append(v)
            if truncated:
                break
        if not truncated:
            expanded_nodes.add(u)
        # Enqueue any newly discovered vertices added during `u`'s expansion
        while len(queue) < len(states):
            queue.append(len(queue))

    return _BFSGraph(states, idx_by_key, key_names, init_nodes, expanded_nodes, adj_all, adj_by_action, truncated)


def _explore_bfs_auto(
    spec: bc.Spec,
    user_actions: list[_ActionInfo],
    has_declared_actions: bool,
    max_states: int,
    fallback_init_state: dict[str, Any],
    terminal_ast: Any,
    has_explicit_terminal: bool,
    comm_pairs: list[tuple[int, int]],
    need_reachability: bool,
) -> _BFSGraph | rust_bridge.StructureBfsSummary:
    if spec.decls and (forge_bin := _active_rust_forge()) is not None:
        sem, _ = _build_bfs_semantics(spec, user_actions, has_declared_actions)
        term_bexpr = domain_tv._fold(_ast_to_side_b(terminal_ast))
        summary = rust_bridge.structure_bfs_rust(
            sem,
            has_declared_actions,
            max_states,
            fallback_init_state,
            term_bexpr,
            has_explicit_terminal,
            comm_pairs,
            need_reachability,
            forge_bin_path=forge_bin,
        )
        if summary is not None:
            return summary
    return _explore_bfs_graph(spec, user_actions, has_declared_actions, max_states, fallback_init_state)


def iterative_tarjan_scc(num_nodes: int, adj: list[list[int]]) -> list[list[int]]:
    """Iterative (non-recursive) Tarjan strongly-connected-components algorithm in O(V + E)."""
    index = 0
    indices = [-1] * num_nodes
    lowlink = [0] * num_nodes
    on_stack = [False] * num_nodes
    stack: list[int] = []
    sccs: list[list[int]] = []

    for start in range(num_nodes):
        if indices[start] != -1:
            continue
        indices[start] = lowlink[start] = index
        index += 1
        stack.append(start)
        on_stack[start] = True
        call_stack: list[list[int]] = [[start, 0]]

        while call_stack:
            frame = call_stack[-1]
            v, ei = frame[0], frame[1]
            edges_v = adj[v]
            if ei < len(edges_v):
                w = edges_v[ei]
                frame[1] = ei + 1
                if indices[w] == -1:
                    indices[w] = lowlink[w] = index
                    index += 1
                    stack.append(w)
                    on_stack[w] = True
                    call_stack.append([w, 0])
                elif on_stack[w] and indices[w] < lowlink[v]:
                    lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp: list[int] = []
                    while True:
                        w = stack.pop()
                        on_stack[w] = False
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(comp)
    return sccs


# ------------------------------------------------------------------ The 6 Structural Pillars
def _audit_coverage(
    spec: bc.Spec,
    decl_spec: _Display,
    user_actions: list[_ActionInfo],
    has_declared_actions: bool,
    terminal_ast: Any,
    bfs: _BFSGraph | rust_bridge.StructureBfsSummary,
    max_states: int,
) -> tuple[list[str], bool]:
    """Pillar 1: 1-state DRAT Guard Partition Coverage + Reachable BFS Deadlocks."""
    if not has_declared_actions:
        return ["[structure] coverage: N/A (no named actions; see scc deadlock check)"], False

    lines: list[str] = []
    defect = False

    b = _SymbolicBuilder(spec, 1)
    b.require_assume(0)
    b.require_ast(terminal_ast, 0, neg=True)
    for ai in user_actions:
        b.require_ast(ai.xry_action.guard, 0, neg=True)
    status, witness = b.solve()

    if status == "UNSAT":
        guard_part = "COVERED (1-state DRAT-certified)"
    else:
        assert witness is not None
        s0 = witness[0]
        if (
            not _holds_all(spec.rules, s0)
            or _eval_ast(terminal_ast, s0)
            or any(_eval_ast(ai.xry_action.guard, s0) for ai in user_actions)
        ):
            raise runner.XiryuError("structure: internal error: coverage SAT witness did not replay")
        defect = True
        rtag = bfs.reachability_tag(s0)
        guard_part = f"HOLE (witness s0 [{rtag}] = {_fmt_state(s0, decl_spec)})"

    if isinstance(bfs, rust_bridge.StructureBfsSummary):
        dl_count = bfs.deadlock_count
        st0_dl = bfs.deadlock_samples[0] if bfs.deadlock_samples else None
        explored_count = bfs.num_states
    else:
        deadlock_nodes = [
            u
            for u, st in enumerate(bfs.states)
            if u in bfs.expanded_nodes and not _eval_ast(terminal_ast, st) and not bfs.adj_all[u]
        ]
        dl_count = len(deadlock_nodes)
        st0_dl = bfs.states[deadlock_nodes[0]] if deadlock_nodes else None
        explored_count = len(bfs.states)

    if dl_count > 0:
        assert st0_dl is not None
        defect = True
        syn_guards = [ai.label for ai in user_actions if _eval_ast(ai.xry_action.guard, st0_dl)]
        note = (
            f"; guard(s) {', '.join(syn_guards)} hold syntactically but have 0 valid post-states"
            if syn_guards
            else ""
        )
        dl_part = (
            f"REACHABLE DEADLOCK ({dl_count} state(s); "
            f"first witness = {_fmt_state(st0_dl, decl_spec)}{note})"
        )
    elif bfs.truncated:
        defect = True
        dl_part = f"deadlock search TRUNCATED at --max-states={max_states} (0 deadlocks in explored prefix; incomplete)"
    else:
        dl_part = f"0 reachable deadlocks ({explored_count} state(s) explored)"

    lines.append(f"[structure] coverage: {guard_part}; {dl_part}")
    return lines, defect


def _intra_det_builder(spec: bc.Spec, act: bc.Action | None) -> _SymbolicBuilder:
    b = _SymbolicBuilder(spec, 3)
    b.require_assume(0)
    b.require_assume(1)
    b.require_assume(2)
    b.require_action(act, 0, 1)
    b.require_action(act, 0, 2)
    b.require_state_neq(1, 2)
    return b


def _decode_intra_det(
    spec: bc.Spec,
    act: bc.Action | None,
    status: str,
    states: list[dict[str, Any]] | None,
) -> tuple[bool, tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None]:
    key = act.name if act is not None else "__trans"
    if status == "UNSAT":
        return True, None
    assert states is not None
    s0, s1, s2 = states[0], states[1], states[2]
    if (
        s1 == s2
        or not (_holds_all(spec.rules, s0) and _holds_all(spec.rules, s1) and _holds_all(spec.rules, s2))
        or not (_step_holds(spec, act, s0, s1) and _step_holds(spec, act, s0, s2))
    ):
        raise runner.XiryuError(f"structure: internal error: determinism SAT witness did not replay for {key}")
    return False, (s0, s1, s2)


def _populate_det_cache(
    spec: bc.Spec,
    inspected: list[_ActionInfo],
    cache: dict[str, tuple[bool, tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None]],
) -> None:
    missing = [ai for ai in inspected if ai.xry_action.name not in cache]
    if not missing:
        return
    builders = [_intra_det_builder(spec, ai.xry_action) for ai in missing]
    for ai, (st, states) in zip(missing, _solve_builders_batch(builders)):
        cache[ai.xry_action.name] = _decode_intra_det(spec, ai.xry_action, st, states)


def _check_intra_deterministic(
    spec: bc.Spec,
    act: bc.Action | None,
    cache: dict[str, tuple[bool, tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None]],
) -> tuple[bool, tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None]:
    key = act.name if act is not None else "__trans"
    if key in cache:
        return cache[key]
    st, states = _intra_det_builder(spec, act).solve()
    res = _decode_intra_det(spec, act, st, states)
    cache[key] = res
    return res


def _audit_determinism(
    spec: bc.Spec,
    decl_spec: _Display,
    inspected: list[_ActionInfo],
    has_declared_actions: bool,
    bfs: _BFSGraph | rust_bridge.StructureBfsSummary,
    det_cache: dict[str, tuple[bool, tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None]],
) -> tuple[list[str], bool]:
    """Pillar 2: 3-state DRAT Intra-Action Determinism & Pairwise Inter-Action Conflict / Confluent Overlap."""
    lines: list[str] = []
    defect = False

    if not has_declared_actions:
        is_det, wit = _check_intra_deterministic(spec, None, det_cache)
        if is_det:
            lines.append("[structure] determinism: DETERMINISTIC (raw `trans`, 3-state DRAT-certified)")
        else:
            assert wit is not None
            s0, s1, s2 = wit
            defect = True
            rtag = bfs.reachability_tag(s0)
            lines.append(
                f"[structure] determinism: NON-DETERMINISTIC (raw `trans`: witness s0 [{rtag}] = "
                f"{_fmt_state(s0, decl_spec)} -> s1 = {_fmt_state(s1, decl_spec)} vs s2 = {_fmt_state(s2, decl_spec)})"
            )
        return lines, defect

    n_nondet = 0
    n_conflict = 0
    n_confluent = 0
    n_disjoint = 0
    detail_lines: list[str] = []

    missing_det = [ai for ai in inspected if ai.xry_action.name not in det_cache]
    pair_specs: list[tuple[_ActionInfo, _ActionInfo, str]] = []
    conf_builders: list[_SymbolicBuilder] = []
    for i in range(len(inspected)):
        for j in range(i + 1, len(inspected)):
            a_i = inspected[i]
            a_j = inspected[j]
            pair_lbl = f"({domain_tv.printable(a_i.label)}, {domain_tv.printable(a_j.label)})"
            pair_specs.append((a_i, a_j, pair_lbl))
            b_conf = _SymbolicBuilder(spec, 3)
            b_conf.require_assume(0)
            b_conf.require_assume(1)
            b_conf.require_assume(2)
            b_conf.require_action(a_i.xry_action, 0, 1)
            b_conf.require_action(a_j.xry_action, 0, 2)
            b_conf.require_state_neq(1, 2)
            conf_builders.append(b_conf)

    phase1_builders = [_intra_det_builder(spec, ai.xry_action) for ai in missing_det] + conf_builders
    phase1_results = _solve_builders_batch(phase1_builders)
    for ai, (st, states) in zip(missing_det, phase1_results[: len(missing_det)]):
        det_cache[ai.xry_action.name] = _decode_intra_det(spec, ai.xry_action, st, states)
    conf_results = phase1_results[len(missing_det) :]

    for ai in inspected:
        is_det, wit = det_cache[ai.xry_action.name]
        if is_det:
            detail_lines.append(f"  action {domain_tv.printable(ai.label)}: DETERMINISTIC (DRAT-certified)")
        else:
            assert wit is not None
            s0, s1, s2 = wit
            n_nondet += 1
            defect = True
            rtag = bfs.reachability_tag(s0)
            detail_lines.append(
                f"  action {domain_tv.printable(ai.label)}: NON-DETERMINISTIC "
                f"(witness s0 [{rtag}] = {_fmt_state(s0, decl_spec)} -> "
                f"s1 = {_fmt_state(s1, decl_spec)} vs s2 = {_fmt_state(s2, decl_spec)})"
            )

    ov_jobs: list[tuple[int, _ActionInfo, _ActionInfo, str, _SymbolicBuilder]] = []
    for (a_i, a_j, pair_lbl), (st_conf, wit_conf) in zip(pair_specs, conf_results):
        if st_conf == "SAT":
            assert wit_conf is not None
            s0, s1, s2 = wit_conf[0], wit_conf[1], wit_conf[2]
            if (
                s1 == s2
                or not (_step_holds(spec, a_i.xry_action, s0, s1) and _step_holds(spec, a_j.xry_action, s0, s2))
            ):
                raise runner.XiryuError("structure: internal error: pairwise conflict SAT witness did not replay")
            n_conflict += 1
            defect = True
            rtag = bfs.reachability_tag(s0)
            detail_lines.append(
                f"  pair {pair_lbl}: CONFLICT (witness s0 [{rtag}] = {_fmt_state(s0, decl_spec)}: "
                f"{domain_tv.printable(a_i.label)} -> {_fmt_state(s1, decl_spec)}, "
                f"{domain_tv.printable(a_j.label)} -> {_fmt_state(s2, decl_spec)})"
            )
        else:
            b_ov = _SymbolicBuilder(spec, 2)
            b_ov.require_assume(0)
            b_ov.require_assume(1)
            b_ov.require_action(a_i.xry_action, 0, 1)
            b_ov.require_action(a_j.xry_action, 0, 1)
            slot_idx = len(detail_lines)
            detail_lines.append("")
            ov_jobs.append((slot_idx, a_i, a_j, pair_lbl, b_ov))

    if ov_jobs:
        ov_results = _solve_builders_batch([job[4] for job in ov_jobs])
        for (slot_idx, a_i, a_j, pair_lbl, _), (st_ov, wit_ov) in zip(ov_jobs, ov_results):
            if st_ov == "UNSAT":
                n_disjoint += 1
                detail_lines[slot_idx] = f"  pair {pair_lbl}: DISJOINT (DRAT-certified)"
            else:
                assert wit_ov is not None
                s0, s1 = wit_ov[0], wit_ov[1]
                if not (_step_holds(spec, a_i.xry_action, s0, s1) and _step_holds(spec, a_j.xry_action, s0, s1)):
                    raise runner.XiryuError("structure: internal error: confluent overlap witness did not replay")
                n_confluent += 1
                rtag = bfs.reachability_tag(s0)
                detail_lines[slot_idx] = (
                    f"  pair {pair_lbl}: CONFLUENT OVERLAP (witness s0 [{rtag}] = "
                    f"{_fmt_state(s0, decl_spec)} -> s1 = {_fmt_state(s1, decl_spec)})"
                )

    summary = (
        "DETERMINISTIC & CONFLICT-FREE"
        if (n_nondet == 0 and n_conflict == 0)
        else f"CONFLICTS/NON-DETERMINISM FOUND ({n_nondet} non-deterministic, {n_conflict} conflict(s))"
    )
    lines.append(
        f"[structure] determinism: {summary} "
        f"(actions={len(inspected)}, disjoint={n_disjoint}, confluent_overlap={n_confluent}, conflicts={n_conflict})"
    )
    lines.extend(detail_lines)
    return lines, defect


def _audit_idempotence(
    spec: bc.Spec,
    decl_spec: _Display,
    inspected: list[_ActionInfo],
    has_declared_actions: bool,
    bfs: _BFSGraph | rust_bridge.StructureBfsSummary | None,
) -> tuple[list[str], bool]:
    """Pillar 3: 3-state DRAT Semilattice Idempotence (stutter vs dedup-guarded vs non-idempotent)."""
    targets: list[tuple[bc.Action | None, str]] = (
        [(ai.xry_action, ai.label) for ai in inspected]
        if has_declared_actions
        else [(None, "trans")]
    )
    lines: list[str] = []
    detail_lines: list[str] = [""] * len(targets)
    n_stutter = 0
    n_dedup = 0
    n_mixed = 0
    n_non_idem = 0

    b3_list: list[_SymbolicBuilder] = []
    for act, _ in targets:
        b = _SymbolicBuilder(spec, 3)
        b.require_assume(0)
        b.require_assume(1)
        b.require_assume(2)
        b.require_action(act, 0, 1)
        b.require_action(act, 1, 2)
        b.require_state_neq(1, 2)
        b3_list.append(b)
    b3_results = _solve_builders_batch(b3_list)

    stut_jobs: list[tuple[int, bc.Action | None, str, _SymbolicBuilder]] = []
    for idx, ((act, label), (status, states)) in enumerate(zip(targets, b3_results)):
        plbl = domain_tv.printable(label)
        if status == "SAT":
            assert states is not None
            s0, s1, s2 = states[0], states[1], states[2]
            if (
                s1 == s2
                or not (_step_holds(spec, act, s0, s1) and _step_holds(spec, act, s1, s2))
            ):
                raise runner.XiryuError(f"structure: internal error: idempotence SAT witness did not replay for {plbl}")
            n_non_idem += 1
            rtag = f" [{bfs.reachability_tag(s0)}]" if bfs is not None else ""
            detail_lines[idx] = (
                f"  action {plbl}: NON-IDEMPOTENT "
                f"(witness s0{rtag} = {_fmt_state(s0, decl_spec)} -> "
                f"s1 = {_fmt_state(s1, decl_spec)} -> s2 = {_fmt_state(s2, decl_spec)})"
            )
            continue

        b_stut = _SymbolicBuilder(spec, 2)
        b_stut.require_assume(0)
        b_stut.require_assume(1)
        b_stut.require_action(act, 0, 1)
        neg_self_parts = list(spec.transitions) + ([act.guard, act.effect] if act is not None else [])
        b_stut.require_ast(bc._make_and(tuple(neg_self_parts)), 1, 1, neg=True)
        stut_jobs.append((idx, act, plbl, b_stut))

    rep_jobs: list[tuple[int, bc.Action | None, str, _SymbolicBuilder]] = []
    if stut_jobs:
        stut_results = _solve_builders_batch([j[3] for j in stut_jobs])
        for (idx, act, plbl, _), (st_stut, w_stut) in zip(stut_jobs, stut_results):
            if st_stut == "UNSAT":
                n_stutter += 1
                detail_lines[idx] = f"  action {plbl}: IDEMPOTENT (stutter: {plbl}({plbl}(s)) == {plbl}(s), DRAT-certified)"
                continue
            assert w_stut is not None
            if not (_step_holds(spec, act, w_stut[0], w_stut[1]) and not _step_holds(spec, act, w_stut[1], w_stut[1])):
                raise runner.XiryuError(f"structure: internal error: dedup SAT witness did not replay for {plbl}")

            b_rep = _SymbolicBuilder(spec, 2)
            b_rep.require_assume(0)
            b_rep.require_assume(1)
            b_rep.require_action(act, 0, 1)
            b_rep.require_action(act, 1, 1)
            rep_jobs.append((idx, act, plbl, b_rep))

    if rep_jobs:
        rep_results = _solve_builders_batch([j[3] for j in rep_jobs])
        for (idx, act, plbl, _), (st_rep, w_rep) in zip(rep_jobs, rep_results):
            if st_rep == "UNSAT":
                n_dedup += 1
                detail_lines[idx] = (
                    f"  action {plbl}: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)"
                )
            else:
                assert w_rep is not None
                if not (_step_holds(spec, act, w_rep[0], w_rep[1]) and _step_holds(spec, act, w_rep[1], w_rep[1])):
                    raise runner.XiryuError(f"structure: internal error: stutter SAT witness did not replay for {plbl}")
                n_mixed += 1
                detail_lines[idx] = (
                    f"  action {plbl}: IDEMPOTENT "
                    "(mixed stutter/dedup-guarded: stutters when re-enabled, otherwise disabled, DRAT-certified)"
                )

    defect = n_non_idem > 0
    head = "ALL IDEMPOTENT" if not defect else f"{n_non_idem} NON-IDEMPOTENT"
    mixed_part = f", mixed={n_mixed}" if n_mixed else ""
    lines.append(
        f"[structure] idempotence: {head} "
        f"(stutter={n_stutter}, dedup_guarded={n_dedup}{mixed_part}, non_idempotent={n_non_idem})"
    )
    lines.extend(detail_lines)
    return lines, defect


def _has_next_lit(node: Any) -> bool:
    return any(isinstance(n, bc.LitNode) and n.is_next for n in bc._walk_ast(node))


def _functional_candidate_and_builder(
    spec: bc.Spec,
    act: bc.Action,
) -> tuple[dict[tuple[str, Any], Any], _SymbolicBuilder] | None:
    bool_true: dict[str, list[Any]] = {d.name: [] for d in spec.decls if d.kind == "bool"}
    bool_false: dict[str, list[Any]] = {d.name: [] for d in spec.decls if d.kind == "bool"}
    val_pos: dict[str, dict[Any, list[Any]]] = {
        d.name: {v: [] for v in d.values} for d in spec.decls if d.kind != "bool"
    }
    val_neg: dict[str, dict[Any, list[Any]]] = {
        d.name: {v: [] for v in d.values} for d in spec.decls if d.kind != "bool"
    }

    def _collect(node: Any, cond_cur: Any) -> bool:
        if not _has_next_lit(node):
            return True
        if isinstance(node, bc.AndNode):
            return all(_collect(item, cond_cur) for item in node.items)
        if isinstance(node, bc.ImpNode) and not _has_next_lit(node.lhs):
            return _collect(node.rhs, bc._make_and((cond_cur, node.lhs)))
        if isinstance(node, bc.LitNode) and node.is_next:
            vname, vval = node.atom
            if vval is None:
                (bool_true[vname] if node.positive else bool_false[vname]).append(cond_cur)
            else:
                (val_pos[vname][vval] if node.positive else val_neg[vname][vval]).append(cond_cur)
            return True
        if isinstance(node, bc.NotNode) and isinstance(node.sub, bc.IffNode):
            iff = node.sub
            return _collect_iff(iff, not iff.negated, cond_cur)
        if isinstance(node, bc.IffNode):
            return _collect_iff(node, node.negated, cond_cur)
        if isinstance(node, bc.OrNode):
            enum_name: str | None = None
            pairs: list[tuple[Any, Any]] = []
            ok_enum = True
            for item in node.items:
                if not isinstance(item, bc.AndNode):
                    ok_enum = False
                    break
                nxt_lits = [x for x in item.items if isinstance(x, bc.LitNode) and x.is_next and x.positive and x.atom[1] is not None]
                cur_rest = [x for x in item.items if not (isinstance(x, bc.LitNode) and x.is_next)]
                if len(nxt_lits) != 1 or len(cur_rest) + 1 != len(item.items) or any(_has_next_lit(r) for r in cur_rest):
                    ok_enum = False
                    break
                nm, vl = nxt_lits[0].atom
                if enum_name is None:
                    enum_name = nm
                elif enum_name != nm:
                    ok_enum = False
                    break
                pairs.append((vl, bc._make_and(tuple(cur_rest))))
            if ok_enum and enum_name is not None:
                for vl, r_ast in pairs:
                    val_pos[enum_name][vl].append(bc._make_and((cond_cur, r_ast)))
                return True
            cur_parts = [x for x in node.items if not _has_next_lit(x)]
            nxt_parts = [x for x in node.items if _has_next_lit(x)]
            if len(nxt_parts) == 1:
                extra_cond = bc._make_and(tuple(bc._neg_ast(c) for c in cur_parts))
                return _collect(nxt_parts[0], bc._make_and((cond_cur, extra_cond)))
        return False

    def _collect_iff(iff: bc.IffNode, negated: bool, cond_cur: Any) -> bool:
        lit_side: bc.LitNode | None = None
        other_side: Any = None
        if isinstance(iff.lhs, bc.LitNode) and iff.lhs.is_next and iff.lhs.atom[1] is None and not _has_next_lit(iff.rhs):
            lit_side, other_side = iff.lhs, iff.rhs
        elif isinstance(iff.rhs, bc.LitNode) and iff.rhs.is_next and iff.rhs.atom[1] is None and not _has_next_lit(iff.lhs):
            lit_side, other_side = iff.rhs, iff.lhs
        if lit_side is None:
            return False
        eff_neg = negated ^ (not lit_side.positive)
        rhs_ast = bc._neg_ast(other_side) if eff_neg else other_side
        vname = lit_side.atom[0]
        bool_true[vname].append(bc._make_and((cond_cur, rhs_ast)))
        bool_false[vname].append(bc._make_and((cond_cur, bc._neg_ast(rhs_ast))))
        return True

    for root in (*spec.transitions, act.effect):
        if not _collect(root, bc.BoolConst(True)):
            return None

    f_map: dict[tuple[str, Any], Any] = {}
    for d in spec.decls:
        if d.kind == "bool":
            t_conds = bool_true[d.name]
            f_conds = bool_false[d.name]
            if not t_conds and not f_conds:
                return None
            if t_conds:
                f_map[(d.name, None)] = bc._make_or(tuple(t_conds))
            else:
                f_map[(d.name, None)] = bc._neg_ast(bc._make_or(tuple(f_conds)))
        elif len(d.values) == 1:
            f_map[(d.name, d.values[0])] = bc.BoolConst(True)
        else:
            p_map = val_pos[d.name]
            n_map = val_neg[d.name]
            has_pos = any(bool(p_map[v]) for v in d.values)
            has_neg = any(bool(n_map[v]) for v in d.values)
            if not has_pos and not has_neg:
                return None
            for v in d.values:
                if has_pos and not has_neg:
                    f_map[(d.name, v)] = bc._make_or(tuple(p_map[v]))
                elif has_neg and not has_pos:
                    f_map[(d.name, v)] = bc._neg_ast(bc._make_or(tuple(n_map[v])))
                else:
                    f_map[(d.name, v)] = bc._make_and(
                        (bc._make_or(tuple(p_map[v])), bc._neg_ast(bc._make_or(tuple(n_map[v]))))
                    )

    b_chk = _SymbolicBuilder(spec, 2)
    b_chk.require_assume(0)
    b_chk.require_assume(1)
    b_chk.require_action(act, 0, 1)
    mismatch_lits: list[int] = []
    for atom in spec.atoms:
        v1 = b_chk.atom_var(1, atom)
        zf = b_chk.tseitin_ast(f_map[atom], 0)
        dm = b_chk.emitter.fresh()
        mismatch_lits.append(dm)
        b_chk.clauses.append([-dm, v1, zf])
        b_chk.clauses.append([-dm, -v1, -zf])
    b_chk.clauses.append(mismatch_lits)
    return f_map, b_chk


def _populate_func_cache(
    spec: bc.Spec,
    actions: list[_ActionInfo],
    func_cache: dict[str, dict[tuple[str, Any], Any] | None],
) -> None:
    pending: list[tuple[str, dict[tuple[str, Any], Any], _SymbolicBuilder]] = []
    seen: set[str] = set()
    for ai in actions:
        nm = ai.xry_action.name
        if nm in func_cache or nm in seen:
            continue
        seen.add(nm)
        cand = _functional_candidate_and_builder(spec, ai.xry_action)
        if cand is None:
            func_cache[nm] = None
        else:
            f_map, b_chk = cand
            pending.append((nm, f_map, b_chk))
    if pending:
        for (nm, f_map, _), (st_chk, _) in zip(pending, _solve_builders_batch([p[2] for p in pending])):
            func_cache[nm] = f_map if st_chk == "UNSAT" else None


def _decode_functional_state(
    spec: bc.Spec,
    f_map: dict[tuple[str, Any], Any],
    cur_state: dict[str, Any],
) -> dict[str, Any] | None:
    nxt: dict[str, Any] = {}
    for d in spec.decls:
        if d.kind == "bool":
            nxt[d.name] = _eval_ast(f_map[(d.name, None)], cur_state)
        else:
            on = [v for v in d.values if _eval_ast(f_map[(d.name, v)], cur_state)]
            if len(on) != 1:
                return None
            nxt[d.name] = on[0]
    return nxt


def _functional_asym_builder(
    spec: bc.Spec,
    first: _ActionInfo,
    f_first: dict[tuple[str, Any], Any],
    second: _ActionInfo,
    f_second: dict[tuple[str, Any], Any],
) -> _SymbolicBuilder:
    b_en = _SymbolicBuilder(spec, 3)
    b_en.require_assume(0)
    b_en.require_assume(1)
    b_en.require_assume(2)
    b_en.require_action(first.xry_action, 0, 1)
    b_en.require_action(second.xry_action, 1, 2)
    s0_lits = {atom: b_en.atom_var(0, atom) for atom in spec.atoms}
    s1_ba_lits, step_ok_second = b_en.encode_functional_step(second.xry_action, f_second, s0_lits)
    _, step_ok_first_after = b_en.encode_functional_step(first.xry_action, f_first, s1_ba_lits)
    b_en.clauses.append([-step_ok_second, -step_ok_first_after])
    return b_en


def _replay_functional_asym(
    spec: bc.Spec,
    first: _ActionInfo,
    f_first: dict[tuple[str, Any], Any],
    second: _ActionInfo,
    f_second: dict[tuple[str, Any], Any],
    states: list[dict[str, Any]],
) -> dict[str, Any]:
    s0, s1, s2 = states[0], states[1], states[2]
    if (
        not (_holds_all(spec.rules, s0) and _holds_all(spec.rules, s1) and _holds_all(spec.rules, s2))
        or not (_step_holds(spec, first.xry_action, s0, s1) and _step_holds(spec, second.xry_action, s1, s2))
    ):
        raise runner.XiryuError("structure: internal error: functional enablement SAT witness did not replay")
    s1_ba = _decode_functional_state(spec, f_second, s0)
    if s1_ba is not None and _holds_all(spec.rules, s1_ba) and _step_holds(spec, second.xry_action, s0, s1_ba):
        s2_ba = _decode_functional_state(spec, f_first, s1_ba)
        if s2_ba is not None and _holds_all(spec.rules, s2_ba) and _step_holds(spec, first.xry_action, s1_ba, s2_ba):
            raise runner.XiryuError(
                "structure: internal error: functional enablement SAT witness had feasible reverse order"
            )
    return s0


def _guard_asym_builders(
    spec: bc.Spec,
    first: _ActionInfo,
    second: _ActionInfo,
) -> tuple[_SymbolicBuilder, _SymbolicBuilder]:
    b1 = _SymbolicBuilder(spec, 3)
    b1.require_assume(0)
    b1.require_assume(1)
    b1.require_assume(2)
    b1.require_action(first.xry_action, 0, 1)
    b1.require_action(second.xry_action, 1, 2)
    b1.require_ast(second.xry_action.guard, 0, neg=True)

    b2 = _SymbolicBuilder(spec, 4)
    b2.require_assume(0)
    b2.require_assume(1)
    b2.require_assume(2)
    b2.require_assume(3)
    b2.require_action(first.xry_action, 0, 1)
    b2.require_action(second.xry_action, 1, 2)
    b2.require_action(second.xry_action, 0, 3)
    b2.require_ast(first.xry_action.guard, 3, neg=True)
    return b1, b2


def _two_step_seq_builder(spec: bc.Spec, first: _ActionInfo, second: _ActionInfo) -> _SymbolicBuilder:
    b_seq = _SymbolicBuilder(spec, 3)
    b_seq.require_assume(0)
    b_seq.require_assume(1)
    b_seq.require_assume(2)
    b_seq.require_action(first.xry_action, 0, 1)
    b_seq.require_action(second.xry_action, 1, 2)
    return b_seq


def _audit_commutativity(
    spec: bc.Spec,
    decl_spec: _Display,
    inspected: list[_ActionInfo],
    has_declared_actions: bool,
    explicit_actions_filter: bool,
    bfs: _BFSGraph | rust_bridge.StructureBfsSummary,
    max_states: int,
    det_cache: dict[str, tuple[bool, tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None]],
) -> tuple[list[str], bool]:
    """Pillar 4: 5-state DRAT Diamond Commutativity + Reachable/Symbolic Enablement Symmetry."""
    if not has_declared_actions or len(inspected) < 2:
        return ["[structure] commutativity: N/A (fewer than 2 named actions)"], False

    if len(inspected) > MAX_AUTO_COMMUTATIVITY_ACTIONS and not explicit_actions_filter:
        return [
            f"[structure] commutativity: SKIPPED (spec has {len(inspected)} > {MAX_AUTO_COMMUTATIVITY_ACTIONS} "
            "actions; pass `--actions ACT1,ACT2,...` to audit specific pairs)"
        ], True

    lines: list[str] = []
    n_commutes = 0
    n_diamond_safe = 0
    n_order_dep = 0
    n_trunc_unverified = 0
    n_non_comm = 0
    func_cache: dict[str, dict[tuple[str, Any], Any] | None] = {}

    _populate_det_cache(spec, inspected, det_cache)

    # Collect all pairs and batch 5-state diamond CNF checks.
    pair_meta: list[tuple[int, _ActionInfo, _ActionInfo, str, str, str, bool]] = []
    dia_jobs: list[tuple[int, _ActionInfo, _ActionInfo, _SymbolicBuilder]] = []
    pidx = 0
    for i in range(len(inspected)):
        for j in range(i + 1, len(inspected)):
            a = inspected[i]
            b = inspected[j]
            la = domain_tv.printable(a.label)
            lb = domain_tv.printable(b.label)
            pair_lbl = f"({la}, {lb})"
            det_ok = det_cache[a.xry_action.name][0] and det_cache[b.xry_action.name][0]
            pair_meta.append((pidx, a, b, la, lb, pair_lbl, det_ok))
            if det_ok:
                b_dia = _SymbolicBuilder(spec, 5)
                for layer in range(5):
                    b_dia.require_assume(layer)
                b_dia.require_action(a.xry_action, 0, 1)
                b_dia.require_action(b.xry_action, 1, 2)
                b_dia.require_action(b.xry_action, 0, 3)
                b_dia.require_action(a.xry_action, 3, 4)
                b_dia.require_state_neq(2, 4)
                dia_jobs.append((pidx, a, b, b_dia))
            pidx += 1

    dia_by_pair: dict[int, tuple[str, list[dict[str, Any]] | None]] = {}
    if dia_jobs:
        for (p_id, _, _, _), res in zip(dia_jobs, _solve_builders_batch([j[3] for j in dia_jobs])):
            dia_by_pair[p_id] = res

    detail_lines: list[str] = [""] * len(pair_meta)
    pending_enablement: list[tuple[int, _ActionInfo, _ActionInfo, str, str, str]] = []
    asym_by_pair: dict[int, tuple[dict[str, Any], str, str, str] | None] = {}

    for p_id, a, b, la, lb, pair_lbl, det_ok in pair_meta:
        if not det_ok:
            det_a = det_cache[a.xry_action.name][0]
            det_b = det_cache[b.xry_action.name][0]
            nondet_names = ", ".join(nm for nm, ok in ((la, det_a), (lb, det_b)) if not ok)
            n_non_comm += 1
            rel_note = ""
            if not bfs.truncated:
                if isinstance(bfs, rust_bridge.StructureBfsSummary):
                    rel_eq = bool(bfs.pair_results[p_id][0])
                else:
                    adj_a = bfs.adj_by_action[a.xry_action.name]
                    adj_b = bfs.adj_by_action[b.xry_action.name]
                    rel_eq = all(
                        {z for v in adj_a[u] for z in adj_b[v]} == {z for w in adj_b[u] for z in adj_a[w]}
                        for u in range(len(bfs.states))
                    )
                rel_note = (
                    "; reachable relational composition R_a o R_b == R_b o R_a holds"
                    if rel_eq
                    else "; reachable relational composition R_a o R_b != R_b o R_a"
                )
            detail_lines[p_id] = f"  pair {pair_lbl}: NON-COMMUTATIVE (non-deterministic action: {nondet_names}{rel_note})"
            continue

        st_dia, wit_dia = dia_by_pair[p_id]
        if st_dia == "SAT":
            assert wit_dia is not None
            s0, s1_ab, s2_ab, s1_ba, s2_ba = wit_dia
            if (
                s2_ab == s2_ba
                or not (
                    _step_holds(spec, a.xry_action, s0, s1_ab)
                    and _step_holds(spec, b.xry_action, s1_ab, s2_ab)
                    and _step_holds(spec, b.xry_action, s0, s1_ba)
                    and _step_holds(spec, a.xry_action, s1_ba, s2_ba)
                )
            ):
                raise runner.XiryuError("structure: internal error: 5-state diamond SAT witness did not replay")
            n_non_comm += 1
            rtag = bfs.reachability_tag(s0)
            detail_lines[p_id] = (
                f"  pair {pair_lbl}: NON-COMMUTATIVE (divergent state: witness s0 [{rtag}] = "
                f"{_fmt_state(s0, decl_spec)}: {la};{lb} -> {_fmt_state(s1_ab, decl_spec)} -> "
                f"{_fmt_state(s2_ab, decl_spec)} vs {lb};{la} -> {_fmt_state(s1_ba, decl_spec)} -> "
                f"{_fmt_state(s2_ba, decl_spec)})"
            )
            continue

        # 5-state Diamond is DRAT-UNSAT! Check BFS reachable enablement asymmetry first.
        asym_witness: tuple[dict[str, Any], str, str, str] | None = None
        if isinstance(bfs, rust_bridge.StructureBfsSummary):
            aw = bfs.pair_results[p_id][1]
            if aw is not None:
                st_u, ab_first = aw
                if ab_first:
                    asym_witness = (st_u, f"{la};{lb}", f"{lb};{la}", "reachable")
                else:
                    asym_witness = (st_u, f"{lb};{la}", f"{la};{lb}", "reachable")
        elif bfs.expanded_nodes:
            adj_a = bfs.adj_by_action[a.xry_action.name]
            adj_b = bfs.adj_by_action[b.xry_action.name]
            for u in range(len(bfs.states)):
                if (
                    u not in bfs.expanded_nodes
                    or any(v not in bfs.expanded_nodes for v in adj_a[u])
                    or any(w not in bfs.expanded_nodes for w in adj_b[u])
                ):
                    continue
                ab_set = {z for v in adj_a[u] for z in adj_b[v]}
                ba_set = {z for w in adj_b[u] for z in adj_a[w]}
                if ab_set != ba_set:
                    if ab_set and not ba_set:
                        asym_witness = (bfs.states[u], f"{la};{lb}", f"{lb};{la}", "reachable")
                    else:
                        asym_witness = (bfs.states[u], f"{lb};{la}", f"{la};{lb}", "reachable")
                    break
        asym_by_pair[p_id] = asym_witness
        pending_enablement.append((p_id, a, b, la, lb, pair_lbl))

    # Populate functional action adequacy cache in batch ONLY for actions appearing in remaining pairs.
    need_func_actions: list[_ActionInfo] = []
    for p_id, a, b, _, _, _ in pending_enablement:
        need_func_actions.append(a)
        need_func_actions.append(b)
    _populate_func_cache(spec, need_func_actions, func_cache)

    func_pairs: list[tuple[int, _ActionInfo, dict[tuple[str, Any], Any], _ActionInfo, dict[tuple[str, Any], Any], str, str]] = []
    nonfunc_pairs: list[tuple[int, _ActionInfo, _ActionInfo, str, str]] = []
    for p_id, a, b, la, lb, _ in pending_enablement:
        if asym_by_pair[p_id] is not None:
            continue
        f_a = func_cache[a.xry_action.name]
        f_b = func_cache[b.xry_action.name]
        if f_a is not None and f_b is not None:
            func_pairs.append((p_id, a, f_a, b, f_b, la, lb))
        else:
            nonfunc_pairs.append((p_id, a, b, la, lb))

    # Batch symbolic enablement checks across functional & non-functional pairs.
    univ_drat: dict[int, bool] = {}
    vacuous_map: dict[int, bool] = {}

    if func_pairs:
        func_builders: list[_SymbolicBuilder] = []
        for _, a, f_a, b, f_b, _, _ in func_pairs:
            func_builders.append(_functional_asym_builder(spec, a, f_a, b, f_b))
            func_builders.append(_functional_asym_builder(spec, b, f_b, a, f_a))
        func_res = _solve_builders_batch(func_builders)
        for k, (p_id, a, f_a, b, f_b, la, lb) in enumerate(func_pairs):
            st_ab, w_ab = func_res[2 * k]
            st_ba, w_ba = func_res[2 * k + 1]
            if st_ab == "SAT":
                assert w_ab is not None
                s0 = _replay_functional_asym(spec, a, f_a, b, f_b, w_ab)
                asym_by_pair[p_id] = (s0, f"{la};{lb}", f"{lb};{la}", bfs.reachability_tag(s0))
            elif st_ba == "SAT":
                assert w_ba is not None
                s0 = _replay_functional_asym(spec, b, f_b, a, f_a, w_ba)
                asym_by_pair[p_id] = (s0, f"{lb};{la}", f"{la};{lb}", bfs.reachability_tag(s0))
            else:
                univ_drat[p_id] = True

    if nonfunc_pairs:
        seq_builders: list[_SymbolicBuilder] = []
        for _, a, b, _, _ in nonfunc_pairs:
            seq_builders.append(_two_step_seq_builder(spec, a, b))
            seq_builders.append(_two_step_seq_builder(spec, b, a))
        seq_res = _solve_builders_batch(seq_builders)
        guard_pairs: list[tuple[int, _ActionInfo, _ActionInfo, str, str]] = []
        for k, (p_id, a, b, la, lb) in enumerate(nonfunc_pairs):
            st_ab, _ = seq_res[2 * k]
            st_ba, _ = seq_res[2 * k + 1]
            if st_ab == "UNSAT" and st_ba == "UNSAT":
                univ_drat[p_id] = True
                vacuous_map[p_id] = True
            else:
                guard_pairs.append((p_id, a, b, la, lb))
        if guard_pairs:
            g_builders: list[_SymbolicBuilder] = []
            for _, a, b, _, _ in guard_pairs:
                b1_ab, b2_ab = _guard_asym_builders(spec, a, b)
                b1_ba, b2_ba = _guard_asym_builders(spec, b, a)
                g_builders.extend([b1_ab, b2_ab, b1_ba, b2_ba])
            g_res = _solve_builders_batch(g_builders)
            for k, (p_id, _, _, la, lb) in enumerate(guard_pairs):
                s1_ab, w1_ab = g_res[4 * k]
                s2_ab, w2_ab = g_res[4 * k + 1]
                s1_ba, w1_ba = g_res[4 * k + 2]
                s2_ba, w2_ba = g_res[4 * k + 3]
                if s1_ab == "SAT":
                    assert w1_ab is not None
                    asym_by_pair[p_id] = (w1_ab[0], f"{la};{lb}", f"{lb};{la}", bfs.reachability_tag(w1_ab[0]))
                elif s2_ab == "SAT":
                    assert w2_ab is not None
                    asym_by_pair[p_id] = (w2_ab[0], f"{la};{lb}", f"{lb};{la}", bfs.reachability_tag(w2_ab[0]))
                elif s1_ba == "SAT":
                    assert w1_ba is not None
                    asym_by_pair[p_id] = (w1_ba[0], f"{lb};{la}", f"{la};{lb}", bfs.reachability_tag(w1_ba[0]))
                elif s2_ba == "SAT":
                    assert w2_ba is not None
                    asym_by_pair[p_id] = (w2_ba[0], f"{lb};{la}", f"{la};{lb}", bfs.reachability_tag(w2_ba[0]))

    # Batch vacuity confirmation checks when no reachable 2-step path was found in BFS.
    need_vac_check: list[tuple[int, _SymbolicBuilder]] = []
    for p_id, a, b, _, _, _ in pending_enablement:
        if asym_by_pair[p_id] is None and univ_drat.get(p_id) and not vacuous_map.get(p_id):
            if isinstance(bfs, rust_bridge.StructureBfsSummary):
                has_reachable_2step = bfs.pair_results[p_id][2]
            else:
                has_reachable_2step = any(
                    u in bfs.expanded_nodes
                    and any(
                        v in bfs.expanded_nodes and bfs.adj_by_action[b.xry_action.name][v]
                        for v in bfs.adj_by_action[a.xry_action.name][u]
                    )
                    for u in range(len(bfs.states))
                )
            if not has_reachable_2step:
                need_vac_check.append((p_id, _two_step_seq_builder(spec, a, b)))
    if need_vac_check:
        for (p_id, _), (st_seq, _) in zip(need_vac_check, _solve_builders_batch([x[1] for x in need_vac_check])):
            vacuous_map[p_id] = st_seq == "UNSAT"

    for p_id, a, b, la, lb, pair_lbl in pending_enablement:
        asym_witness = asym_by_pair[p_id]
        if asym_witness is not None:
            w_s0, ok_ord, blk_ord, rtag = asym_witness
            n_diamond_safe += 1
            n_order_dep += 1
            detail_lines[p_id] = (
                f"  pair {pair_lbl}: DIAMOND-SAFE (order-dependent enablement: {ok_ord} enabled while "
                f"{blk_ord} blocked at witness s0 [{rtag}] = {_fmt_state(w_s0, decl_spec)}; "
                "never diverges when both run, DRAT-certified)"
            )
        elif univ_drat.get(p_id):
            n_commutes += 1
            if vacuous_map.get(p_id):
                detail_lines[p_id] = (
                    f"  pair {pair_lbl}: COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, DRAT-certified)"
                )
            else:
                detail_lines[p_id] = (
                    f"  pair {pair_lbl}: COMMUTES (diamond + universal enablement, DRAT-certified)"
                )
        elif not bfs.truncated:
            n_commutes += 1
            detail_lines[p_id] = f"  pair {pair_lbl}: COMMUTES (DRAT diamond + reachable enablement)"
        else:
            n_diamond_safe += 1
            n_trunc_unverified += 1
            detail_lines[p_id] = (
                f"  pair {pair_lbl}: DIAMOND-SAFE (enablement unverified: BFS truncated at --max-states={max_states})"
            )

    defect = (n_non_comm > 0) or (n_diamond_safe > 0)
    if n_non_comm == 0 and n_diamond_safe == 0:
        head = "ALL COMMUTE"
    elif n_non_comm == 0:
        if n_trunc_unverified == 0:
            head = "DIAMOND-SAFE (order-dependent enablement)"
        elif n_order_dep == 0:
            head = f"DIAMOND-SAFE (enablement unverified: BFS truncated at --max-states={max_states})"
        else:
            head = "DIAMOND-SAFE (order-dependent / unverified enablement)"
    else:
        head = f"{n_non_comm} NON-COMMUTATIVE"
    lines.append(
        f"[structure] commutativity: {head} "
        f"(commutes={n_commutes}, diamond_safe={n_diamond_safe}, non_commutative={n_non_comm})"
    )
    lines.extend(detail_lines)
    return lines, defect


def _audit_scc(
    decl_spec: _Display,
    terminal_ast: Any,
    has_explicit_terminal: bool,
    bfs: _BFSGraph | rust_bridge.StructureBfsSummary,
    max_states: int,
) -> tuple[list[str], bool]:
    """Pillar 5: Bounded BFS + Iterative Tarjan SCC & Terminal Trap Analysis."""
    if isinstance(bfs, rust_bridge.StructureBfsSummary):
        num_nodes = bfs.num_states
        if bfs.truncated:
            lines = [
                f"[structure] scc: reachable_states={num_nodes} (TRUNCATED at --max-states={max_states}), "
                f"partial_scc_count={bfs.scc_count}, deadlocks_in_prefix={bfs.deadlock_count} (incomplete)"
            ]
            if bfs.deadlock_samples:
                lines.append(
                    f"  deadlock witness (in explored prefix): {_fmt_state(bfs.deadlock_samples[0], decl_spec)}"
                )
            return lines, True
        defect = (bfs.deadlock_count > 0) or (bfs.trap_scc_count > 0)
        lines = [
            f"[structure] scc: reachable_states={num_nodes}, scc_count={bfs.scc_count}, "
            f"bottom_sccs={bfs.bottom_scc_count}, deadlocks={bfs.deadlock_count}, trap_sccs={bfs.trap_scc_count}"
        ]
        for st in bfs.deadlock_samples:
            lines.append(f"  DEADLOCK state: {_fmt_state(st, decl_spec)}")
        for kind_s, total_len, sample_states in bfs.trap_samples:
            sample = ", ".join(_fmt_state(st, decl_spec) for st in sample_states)
            if total_len > 3:
                sample += f", ... (+{total_len - 3} more)"
            lines.append(f"  TRAP SCC ({kind_s}): [{sample}]")
        for sz in bfs.info_absorbing_sizes:
            lines.append(f"  absorbing ergodic bottom SCC ({sz} states, contains initial states)")
        return lines, defect

    num_nodes = len(bfs.states)
    sccs = iterative_tarjan_scc(num_nodes, bfs.adj_all)

    deadlock_nodes = [
        u
        for u, st in enumerate(bfs.states)
        if u in bfs.expanded_nodes and not _eval_ast(terminal_ast, st) and not bfs.adj_all[u]
    ]

    if bfs.truncated:
        lines = [
            f"[structure] scc: reachable_states={num_nodes} (TRUNCATED at --max-states={max_states}), "
            f"partial_scc_count={len(sccs)}, deadlocks_in_prefix={len(deadlock_nodes)} (incomplete)"
        ]
        if deadlock_nodes:
            lines.append(
                f"  deadlock witness (in explored prefix): {_fmt_state(bfs.states[deadlock_nodes[0]], decl_spec)}"
            )
        return lines, True

    scc_of = [0] * num_nodes
    for cid, comp in enumerate(sccs):
        for u in comp:
            scc_of[u] = cid

    bottom_sccs: list[list[int]] = []
    trap_sccs: list[list[int]] = []
    info_absorbing_sccs: list[list[int]] = []

    for cid, comp in enumerate(sccs):
        is_bottom = all(scc_of[v] == cid for u in comp for v in bfs.adj_all[u])
        if not is_bottom:
            continue
        bottom_sccs.append(comp)
        if has_explicit_terminal:
            has_term = any(_eval_ast(terminal_ast, bfs.states[u]) for u in comp)
            if not has_term:
                trap_sccs.append(comp)
        else:
            cset = set(comp)
            is_deadlock = len(comp) == 1 and not bfs.adj_all[comp[0]]
            is_non_initial_sink = cset.isdisjoint(bfs.init_nodes)
            if is_deadlock or is_non_initial_sink:
                trap_sccs.append(comp)
            elif len(comp) > 1:
                info_absorbing_sccs.append(comp)

    defect = bool(deadlock_nodes) or bool(trap_sccs)
    lines = [
        f"[structure] scc: reachable_states={num_nodes}, scc_count={len(sccs)}, "
        f"bottom_sccs={len(bottom_sccs)}, deadlocks={len(deadlock_nodes)}, trap_sccs={len(trap_sccs)}"
    ]
    for u in deadlock_nodes[:3]:
        lines.append(f"  DEADLOCK state: {_fmt_state(bfs.states[u], decl_spec)}")
    for comp in trap_sccs[:3]:
        ordered = list(reversed(comp))
        sample = ", ".join(_fmt_state(bfs.states[u], decl_spec) for u in ordered[:3])
        if len(ordered) > 3:
            sample += f", ... (+{len(ordered) - 3} more)"
        if len(comp) == 1 and not bfs.adj_all[comp[0]]:
            kind_s = "1-state non-terminal deadlock"
        elif len(comp) == 1:
            kind_s = "1-state absorbing self-loop"
        else:
            kind_s = f"{len(comp)}-state absorbing livelock cycle"
        lines.append(f"  TRAP SCC ({kind_s}): [{sample}]")
    for comp in info_absorbing_sccs[:2]:
        lines.append(f"  absorbing ergodic bottom SCC ({len(comp)} states, contains initial states)")
    return lines, defect


def _identifying_action_label(
    spec: bc.Spec,
    user_actions: list[_ActionInfo],
    has_declared_actions: bool,
    s0: dict[str, Any],
    s1: dict[str, Any],
) -> str:
    if not has_declared_actions:
        return "trans"
    matched = [
        domain_tv.printable(ai.label)
        for ai in user_actions
        if _step_holds(spec, ai.xry_action, s0, s1)
    ]
    return matched[0] if matched else "trans"


def _eval_xry_int(expr: Any, state: dict[str, Any]) -> int:
    return bc._eval_int(expr, {(False, k): v for k, v in state.items() if isinstance(v, int) and not isinstance(v, bool)})


def _audit_conserve(
    expr_str: str,
    int_ast: Any,
    spec: bc.Spec,
    decl_spec: _Display,
    user_actions: list[_ActionInfo],
    has_declared_actions: bool,
) -> tuple[str, bool]:
    """1-step inductive DRAT conservation check: `Phi(s1) != Phi(s0)`."""
    const_val, coeffs = _linearize_int_expr(int_ast)
    b = _SymbolicBuilder(spec, 2)
    b.require_assume(0)
    b.require_assume(1)
    if has_declared_actions:
        if not user_actions:
            b.clauses.append([])
        else:
            b.require_full_trans(user_actions, 0, 1)
    else:
        b.require_action(None, 0, 1)

    map0 = b.encode_linear_int(const_val, coeffs, 0)
    map1 = b.encode_linear_int(const_val, coeffs, 1)
    for shared_val, lit0 in map0.items():
        lit1 = map1.get(shared_val)
        if lit1 is not None:
            b.clauses.append([-lit0, -lit1])

    status, states = b.solve()
    shown_expr = domain_tv.printable(expr_str.strip())
    if status == "UNSAT":
        return f"[structure] conserve: CONSERVED: {shown_expr} (1-step inductive DRAT)", True

    assert states is not None
    s0, s1 = states[0], states[1]
    v0 = _eval_xry_int(int_ast, s0)
    v1 = _eval_xry_int(int_ast, s1)
    if v0 == v1:
        raise runner.XiryuError(f"structure: internal error: conserve SAT witness did not change {shown_expr}")
    act_lbl = _identifying_action_label(spec, user_actions, has_declared_actions, s0, s1)
    return (
        f"[structure] conserve: VIOLATION (conserve): {shown_expr} "
        f"(action {act_lbl}: {v0} -> {v1}; s0 = {_fmt_state(s0, decl_spec)}, s1 = {_fmt_state(s1, decl_spec)})"
    ), False


def _audit_monotone(
    expr_str: str,
    kind: str,
    ast_node: Any,
    spec: bc.Spec,
    decl_spec: _Display,
    user_actions: list[_ActionInfo],
    has_declared_actions: bool,
) -> tuple[str, bool]:
    """1-step inductive DRAT monotonicity check (`Phi(s1) >= Phi(s0)` for int; `Phi(s0) -> Phi(s1)` for bool)."""
    b = _SymbolicBuilder(spec, 2)
    b.require_assume(0)
    b.require_assume(1)
    if has_declared_actions:
        if not user_actions:
            b.clauses.append([])
        else:
            b.require_full_trans(user_actions, 0, 1)
    else:
        b.require_action(None, 0, 1)

    shown_expr = domain_tv.printable(expr_str.strip())
    if kind == "int":
        const_val, coeffs = _linearize_int_expr(ast_node)
        map0 = b.encode_linear_int(const_val, coeffs, 0)
        map1 = b.encode_linear_int(const_val, coeffs, 1)
        vals0 = sorted(map0.keys())
        r = len(vals0)
        ge0 = [0] * r
        ge0[r - 1] = map0[vals0[r - 1]]
        for k in range(r - 2, -1, -1):
            gv = b.emitter.fresh()
            b.clauses.append([-gv, map0[vals0[k]], ge0[k + 1]])
            ge0[k] = gv
        for w1, lit1 in map1.items():
            idx = bisect_right(vals0, w1)
            if idx >= r:
                b.clauses.append([-lit1])
            else:
                b.clauses.append([-lit1, ge0[idx]])

        status, states = b.solve()
        if status == "UNSAT":
            return f"[structure] monotone: MONOTONE (>=): {shown_expr} (1-step inductive DRAT)", True
        assert states is not None
        s0, s1 = states[0], states[1]
        v0 = _eval_xry_int(ast_node, s0)
        v1 = _eval_xry_int(ast_node, s1)
        if not (v1 < v0):
            raise runner.XiryuError(f"structure: internal error: monotone SAT witness did not decrease {shown_expr}")
        act_lbl = _identifying_action_label(spec, user_actions, has_declared_actions, s0, s1)
        return (
            f"[structure] monotone: VIOLATION (monotone): {shown_expr} "
            f"(action {act_lbl}: {v0} -> {v1}; s0 = {_fmt_state(s0, decl_spec)}, s1 = {_fmt_state(s1, decl_spec)})"
        ), False

    # Boolean latch monotonicity: `Phi(s0) ∧ ¬Phi(s1)`
    b.require_ast(ast_node, 0, neg=False)
    b.require_ast(ast_node, 1, neg=True)
    status, states = b.solve()
    if status == "UNSAT":
        return f"[structure] monotone: MONOTONE (latch: true -> true): {shown_expr} (1-step inductive DRAT)", True
    assert states is not None
    s0, s1 = states[0], states[1]
    if not (_eval_ast(ast_node, s0) and not _eval_ast(ast_node, s1)):
        raise runner.XiryuError(f"structure: internal error: boolean monotone witness did not replay for {shown_expr}")
    act_lbl = _identifying_action_label(spec, user_actions, has_declared_actions, s0, s1)
    return (
        f"[structure] monotone: VIOLATION (monotone): {shown_expr} "
        f"(action {act_lbl}: true -> false; s0 = {_fmt_state(s0, decl_spec)}, s1 = {_fmt_state(s1, decl_spec)})"
    ), False


def _audit_symmetry(
    sym_str: str,
    atom_map: dict[tuple[str, Any], tuple[str, Any]],
    var_swap: dict[str, str],
    spec: bc.Spec,
    decl_spec: _Display,
    user_actions: list[_ActionInfo],
    has_declared_actions: bool,
) -> tuple[str, bool]:
    """1-step DRAT equivariance check over `Assume`, `Init`, `Trans`, and `Property`."""
    shown_sym = domain_tv.printable(sym_str.strip())
    user_rules_ast = bc._make_and(tuple(spec.rules[_domain_expr_count(spec) :]))
    init_ast = bc._make_and(tuple(spec.inits))
    if has_declared_actions:
        if user_actions:
            act_disj = bc._make_or(tuple(bc.AndNode((ai.xry_action.guard, ai.xry_action.effect)) for ai in user_actions))
            trans_ast = bc._make_and(tuple(spec.transitions) + (act_disj,))
        else:
            trans_ast = bc.BoolConst(False)
    else:
        trans_ast = bc._make_and(tuple(spec.transitions))

    # 1. Assume(s) <-> Assume(sigma(s)) under Domain(s)
    b_ass = _SymbolicBuilder(spec, 1)
    z_a1 = b_ass.tseitin_ast(user_rules_ast, 0)
    z_a2 = b_ass.tseitin_ast(user_rules_ast, 0, atom_map=atom_map)
    b_ass.clauses.append([z_a1, z_a2])
    b_ass.clauses.append([-z_a1, -z_a2])
    st_ass, w_ass = b_ass.solve()
    if st_ass == "SAT":
        assert w_ass is not None
        s0 = w_ass[0]
        s0_sig = _permute_state(s0, var_swap)
        if _eval_ast(user_rules_ast, s0) == _eval_ast(user_rules_ast, s0_sig):
            raise runner.XiryuError("structure: internal error: Assume symmetry witness did not replay")
        return (
            f"[structure] symmetry: ASYMMETRIC: {shown_sym} "
            f"(component Assume: s = {_fmt_state(s0, decl_spec)}, sigma(s) = {_fmt_state(s0_sig, decl_spec)})"
        ), False

    # 2. Init(s) <-> Init(sigma(s)) under Domain(s) ∧ Assume(s)
    b_ini = _SymbolicBuilder(spec, 1)
    b_ini.require_assume(0)
    z_i1 = b_ini.tseitin_ast(init_ast, 0)
    z_i2 = b_ini.tseitin_ast(init_ast, 0, atom_map=atom_map)
    b_ini.clauses.append([z_i1, z_i2])
    b_ini.clauses.append([-z_i1, -z_i2])
    st_ini, w_ini = b_ini.solve()
    if st_ini == "SAT":
        assert w_ini is not None
        s0 = w_ini[0]
        s0_sig = _permute_state(s0, var_swap)
        if _eval_ast(init_ast, s0) == _eval_ast(init_ast, s0_sig):
            raise runner.XiryuError("structure: internal error: Init symmetry witness did not replay")
        return (
            f"[structure] symmetry: ASYMMETRIC: {shown_sym} "
            f"(component Init: s = {_fmt_state(s0, decl_spec)}, sigma(s) = {_fmt_state(s0_sig, decl_spec)})"
        ), False

    # 3. Trans(s, s') <-> Trans(sigma(s), sigma(s')) under Domain ∧ Assume(s) ∧ Assume(s')
    b_tr = _SymbolicBuilder(spec, 2)
    b_tr.require_assume(0)
    b_tr.require_assume(1)
    z_t1 = b_tr.tseitin_ast(trans_ast, 0, 1)
    z_t2 = b_tr.tseitin_ast(trans_ast, 0, 1, atom_map=atom_map)
    b_tr.clauses.append([z_t1, z_t2])
    b_tr.clauses.append([-z_t1, -z_t2])
    st_tr, w_tr = b_tr.solve()
    if st_tr == "SAT":
        assert w_tr is not None
        s0, s1 = w_tr[0], w_tr[1]
        s0_sig, s1_sig = _permute_state(s0, var_swap), _permute_state(s1, var_swap)
        if _eval_ast(trans_ast, s0, s1) == _eval_ast(trans_ast, s0_sig, s1_sig):
            raise runner.XiryuError("structure: internal error: Trans symmetry witness did not replay")
        return (
            f"[structure] symmetry: ASYMMETRIC: {shown_sym} "
            f"(component Trans: s = {_fmt_state(s0, decl_spec)} -> s' = {_fmt_state(s1, decl_spec)}, "
            f"sigma(s) = {_fmt_state(s0_sig, decl_spec)} -> sigma(s') = {_fmt_state(s1_sig, decl_spec)})"
        ), False

    # 4. Property: Bad(s) <-> Bad(sigma(s)) in `bmc` / `induction` when `forbids` exist
    if spec.mode in ("bmc", "induction") and spec.forbids:
        bad_ast = bc._make_or(tuple(spec.forbids))
        b_pr = _SymbolicBuilder(spec, 1)
        b_pr.require_assume(0)
        z_p1 = b_pr.tseitin_ast(bad_ast, 0)
        z_p2 = b_pr.tseitin_ast(bad_ast, 0, atom_map=atom_map)
        b_pr.clauses.append([z_p1, z_p2])
        b_pr.clauses.append([-z_p1, -z_p2])
        st_pr, w_pr = b_pr.solve()
        if st_pr == "SAT":
            assert w_pr is not None
            s0 = w_pr[0]
            s0_sig = _permute_state(s0, var_swap)
            if _eval_ast(bad_ast, s0) == _eval_ast(bad_ast, s0_sig):
                raise runner.XiryuError("structure: internal error: Property symmetry witness did not replay")
            return (
                f"[structure] symmetry: ASYMMETRIC: {shown_sym} "
                f"(component Property: s = {_fmt_state(s0, decl_spec)}, sigma(s) = {_fmt_state(s0_sig, decl_spec)})"
            ), False

    return f"[structure] symmetry: SYMMETRIC: {shown_sym} (1-step DRAT equivariant)", True


# ------------------------------------------------------------------ Top-Level Orchestration & CLI Entry
def _parse_checks_arg(checks_arg: str | None) -> tuple[str, ...]:
    if checks_arg is None:
        return ALL_CHECKS
    raw = checks_arg.strip()
    if raw == "none":
        return ()
    if not raw:
        raise runner.XiryuError("--checks must be a comma-separated list of checks (or `none`)")
    parts = [p.strip() for p in raw.split(",")]
    if any(not p for p in parts):
        raise runner.XiryuError(f"invalid --checks {checks_arg!r}: empty check name")
    out: list[str] = []
    for p in parts:
        if p == "none":
            if len(parts) > 1:
                raise runner.XiryuError("cannot combine `none` with other check names in --checks")
            return ()
        if p not in ALL_CHECKS:
            raise runner.XiryuError(
                f"unknown check {p!r} in --checks (expected subset of: {', '.join(ALL_CHECKS)}, or `none`)"
            )
        if p not in out:
            out.append(p)
    return tuple(out)


def audit_structure(
    spec_path: Path,
    *,
    domain: str | None = None,
    checks: str | None = None,
    terminals: list[str] | None = None,
    conserves: list[str] | None = None,
    monotones: list[str] | None = None,
    symmetries: list[str] | None = None,
    actions: list[str] | None = None,
    max_states: int = DEFAULT_MAX_STATES,
    strict: bool = False,
) -> AuditResult:
    if isinstance(max_states, bool) or not isinstance(max_states, int) or max_states < 1:
        raise runner.XiryuError(f"--max-states must be >= 1, got {max_states!r}")
    active_checks = _parse_checks_arg(checks)

    try:
        spec, decl_spec, user_actions = _load_spec_input(spec_path, domain)
        if decl_spec is not None and not user_actions and not spec.transitions:
            spec = bc.Spec(
                mode=spec.mode,
                steps=spec.steps,
                decls=spec.decls,
                atoms=spec.atoms,
                inits=spec.inits,
                rules=spec.rules,
                transitions=[bc.BoolConst(False)],
                forbids=spec.forbids,
                eventuallies=spec.eventuallies,
                always_eventuallies=spec.always_eventuallies,
                actions=(),
                justices=spec.justices,
                compassions=spec.compassions,
            )
        has_declared_actions = bool(user_actions)
        containers = _reconstruct_containers(decl_spec) if decl_spec is not None else None
        # Exit (Issue #119): witness states name map cells publicly.
        display: _Display = decl_spec if decl_spec is not None else spec.public_names

        inspected_actions = _resolve_action_filter(actions, user_actions, decl_spec, spec.public_names)
        explicit_actions_filter = bool(actions)

        has_explicit_terminal = bool(terminals)
        if terminals:
            term_asts = tuple(
                _parse_bool_cli_expr(t_str, spec, decl_spec, containers, "--terminal")
                for t_str in terminals
            )
            terminal_ast = bc._make_or(term_asts)
        else:
            terminal_ast = bc.BoolConst(False)

        parsed_conserves = [
            (c_str, _parse_int_cli_expr(c_str, spec, decl_spec, containers, "--conserve"))
            for c_str in (conserves or ())
        ]
        parsed_monotones = [
            (m_str, *_parse_monotone_cli_expr(m_str, spec, decl_spec, containers))
            for m_str in (monotones or ())
        ]
        parsed_symmetries = [
            (s_str, *_parse_symmetry_cli_spec(s_str, spec, decl_spec, containers))
            for s_str in (symmetries or ())
        ]

        # Mandatory Vacuity Gate (DRAT-certified via xiryu-kernel): Init(s0) ∧ Assume(s0)
        sanity = bc.sanity_cnf(spec)
        san_status, san_asg, _ = _solve_cnf_drat(sanity.clauses, sanity.num_vars)
        if san_status == "UNSAT":
            return AuditResult(
                status="VACUOUS",
                exit_code=3,
                lines=("[structure] Result: VACUOUS (init + assume/rule is unsatisfiable)",),
            )
        assert san_asg is not None
        s0_init = sanity.decode_state(san_asg, 0)
        if not _holds_all(spec.inits + spec.rules, s0_init):
            raise runner.XiryuError("structure: internal error: initial state SAT model did not replay")

        out_lines: list[str] = []
        safe_path = domain_tv.printable(str(spec_path))
        if decl_spec is not None:
            out_lines.append(
                f"[structure] Spec: {safe_path} (domain: {domain_tv.printable(decl_spec.schema.name)}, 1-step DRAT TV: PASS)"
            )
        elif domain is not None:
            out_lines.append(
                f"[structure] Spec: {safe_path} (domain: {domain_tv.printable(domain)}, 1-step DRAT TV: PASS)"
            )
        else:
            out_lines.append(f"[structure] Spec: {safe_path}")

        need_bfs = any(c in active_checks for c in ("coverage", "determinism", "idempotence", "commutativity", "scc"))
        if need_bfs:
            comm_eligible = (
                "commutativity" in active_checks
                and has_declared_actions
                and len(inspected_actions) >= 2
                and (len(inspected_actions) <= MAX_AUTO_COMMUTATIVITY_ACTIONS or explicit_actions_filter)
            )
            if comm_eligible:
                act_slot = {ai.xry_action.name: idx for idx, ai in enumerate(user_actions)}
                comm_pairs = [
                    (act_slot[inspected_actions[i].xry_action.name], act_slot[inspected_actions[j].xry_action.name])
                    for i in range(len(inspected_actions))
                    for j in range(i + 1, len(inspected_actions))
                ]
            else:
                comm_pairs = []
            need_reachability = any(
                c in active_checks for c in ("coverage", "determinism", "idempotence", "commutativity")
            )
            bfs = _explore_bfs_auto(
                spec,
                user_actions,
                has_declared_actions,
                max_states,
                s0_init,
                terminal_ast,
                has_explicit_terminal,
                comm_pairs,
                need_reachability,
            )
        else:
            bfs = None

        det_cache: dict[str, tuple[bool, tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None]] = {}
        strict_defect = False

        for chk in active_checks:
            if chk == "coverage":
                assert bfs is not None
                c_lines, c_def = _audit_coverage(
                    spec, display, user_actions, has_declared_actions, terminal_ast, bfs, max_states
                )
                out_lines.extend(c_lines)
                strict_defect = strict_defect or c_def
            elif chk == "determinism":
                assert bfs is not None
                d_lines, d_def = _audit_determinism(
                    spec, display, inspected_actions, has_declared_actions, bfs, det_cache
                )
                out_lines.extend(d_lines)
                strict_defect = strict_defect or d_def
            elif chk == "idempotence":
                i_lines, i_def = _audit_idempotence(
                    spec, display, inspected_actions, has_declared_actions, bfs
                )
                out_lines.extend(i_lines)
                strict_defect = strict_defect or i_def
            elif chk == "commutativity":
                assert bfs is not None
                m_lines, m_def = _audit_commutativity(
                    spec,
                    display,
                    inspected_actions,
                    has_declared_actions,
                    explicit_actions_filter,
                    bfs,
                    max_states,
                    det_cache,
                )
                out_lines.extend(m_lines)
                strict_defect = strict_defect or m_def
            elif chk == "scc":
                assert bfs is not None
                s_lines, s_def = _audit_scc(display, terminal_ast, has_explicit_terminal, bfs, max_states)
                out_lines.extend(s_lines)
                strict_defect = strict_defect or s_def

        obligation_failed = False
        for c_str, c_ast in parsed_conserves:
            line, ok = _audit_conserve(c_str, c_ast, spec, display, user_actions, has_declared_actions)
            out_lines.append(line)
            if not ok:
                obligation_failed = True

        for m_str, m_kind, m_ast in parsed_monotones:
            line, ok = _audit_monotone(m_str, m_kind, m_ast, spec, display, user_actions, has_declared_actions)
            out_lines.append(line)
            if not ok:
                obligation_failed = True

        for s_str, s_amap, s_vswap in parsed_symmetries:
            line, ok = _audit_symmetry(s_str, s_amap, s_vswap, spec, display, user_actions, has_declared_actions)
            out_lines.append(line)
            if not ok:
                obligation_failed = True

        failed = obligation_failed or (strict and strict_defect)
        verdict = "FAIL" if failed else "PASS"
        code = 1 if failed else 0
        out_lines.append(f"[structure] Result: {verdict}")
        return AuditResult(status=verdict, exit_code=code, lines=tuple(out_lines))

    except _ProofRejectedError as e:
        rej_lines = ["[structure] Result: REJECTED"]
        msg = domain_tv.printable(" ".join(str(e).split()))
        if msg:
            rej_lines.append(f"[structure] Detail: {msg}")
        return AuditResult(status="REJECTED", exit_code=4, lines=tuple(rej_lines))


def run_structure_cli(args: argparse.Namespace) -> int:
    res = audit_structure(
        args.spec,
        domain=args.domain,
        checks=args.checks,
        terminals=args.terminals,
        conserves=args.conserves,
        monotones=args.monotones,
        symmetries=args.symmetries,
        actions=args.actions,
        max_states=args.max_states,
        strict=bool(args.strict),
    )
    for ln in res.lines:
        print(ln)
    return res.exit_code
