"""Comprehensive tests for `xiryu-forge/structure_audit.py` and `xiryu.py structure`."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import (
    REPO,
    cadical_path,
    requires_cadical,
    requires_kernel,
    result_line,
    run_cli as run_python_cli,
    speaks_protocol,
)

# Ensure xiryu-forge is on sys.path via root CLI module
_ = REPO / "xiryu.py"
import domain_engine  # noqa: E402
import domain_tv  # noqa: E402
import runner  # noqa: E402
import structure_audit  # noqa: E402


STRUCTURE_RESULT_PREFIX = "[structure] Result: "


def run_cli(*args: str, env: dict | None = None, timeout: int = 120,
            solver_marker: Path | None = None) -> subprocess.CompletedProcess:
    """Compare every existing CLI case, including the exact order and content of witnesses."""
    py = run_python_cli(*args, env=env, timeout=timeout)
    if solver_marker is not None:
        # Give both CLIs the same real-sanity-then-bogus-proof solver.
        solver_marker.unlink()
    exe = "xiryu.exe" if sys.platform == "win32" else "xiryu"
    native = REPO / "xiryu-forge-rs" / "target" / "release" / exe
    if not native.is_file():
        native = native.parent.parent / "debug" / exe
    result = subprocess.run(
        [str(native), *args], cwd=REPO, env=env, capture_output=True,
        text=True, encoding="utf-8", timeout=timeout,
    )
    if (py.returncode, py.stdout) != (result.returncode, result.stdout):
        raise AssertionError(f"structure mismatch for {args}:\nPython: {py}\nNative: {result}")
    return py


def _write_file(directory: Path, name: str, content: str) -> Path:
    path = directory / name
    path.write_text(content, encoding="utf-8")
    return path


def _write_exe(directory: Path, name: str, content: str) -> Path:
    path = _write_file(directory, name, content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class StructureAuditHygieneTest(unittest.TestCase):
    """AST hygiene: stdlib + xiryu-forge only, 0 unused imports, 0 dead helpers."""

    def test_zero_third_party_and_zero_unused_imports_or_dead_defs(self) -> None:
        src_path = REPO / "xiryu-forge" / "structure_audit.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))

        forge_modules = {
            p.stem for p in (REPO / "xiryu-forge").glob("*.py")
        }
        allowed_roots = set(sys.stdlib_module_names) | forge_modules | {"__future__"}

        imported_names: dict[str, int] = {}
        top_defs: dict[str, int] = {}
        public_exports = {
            "ALL_CHECKS",
            "DEFAULT_MAX_STATES",
            "AuditResult",
            "iterative_tarjan_scc",
            "audit_structure",
            "run_structure_cli",
        }

        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    self.assertIn(root, allowed_roots, f"Forbidden non-stdlib import: {alias.name}")
                    bound = alias.asname or root
                    imported_names[bound] = node.lineno
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".", 1)[0]
                self.assertIn(mod, allowed_roots, f"Forbidden non-stdlib from-import: {node.module}")
                for alias in node.names:
                    if alias.name == "annotations" and node.module == "__future__":
                        continue
                    bound = alias.asname or alias.name
                    imported_names[bound] = node.lineno
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name not in public_exports:
                    top_defs[node.name] = node.lineno
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in public_exports:
                        top_defs[target.id] = node.lineno
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id not in public_exports:
                    top_defs[node.target.id] = node.lineno

        # Collect all load references across the module (excluding the defining node header itself).
        load_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                load_names.add(node.id)

        unused_imports = sorted(name for name in imported_names if name not in load_names)
        self.assertEqual(unused_imports, [], f"Unused imports in structure_audit.py: {unused_imports}")

        dead_defs = sorted(name for name in top_defs if name not in load_names)
        self.assertEqual(dead_defs, [], f"Dead top-level definitions in structure_audit.py: {dead_defs}")

        # Also check this test module itself has 0 unused imports and 0 third-party imports
        test_path = Path(__file__).resolve()
        test_tree = ast.parse(test_path.read_text(encoding="utf-8"), filename=str(test_path))
        allowed_test_roots = allowed_roots | {"helpers"}
        test_imports: set[str] = set()
        for node in test_tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    self.assertIn(root, allowed_test_roots)
                    test_imports.add(alias.asname or root)
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".", 1)[0]
                self.assertIn(mod, allowed_test_roots)
                for alias in node.names:
                    if alias.name == "annotations" and node.module == "__future__":
                        continue
                    test_imports.add(alias.asname or alias.name)
        test_loads = {
            n.id for n in ast.walk(test_tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        }
        self.assertEqual(sorted(test_imports - test_loads), [])


@requires_cadical
@requires_kernel
class SoundnessGatesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_option_precedence_and_relative_paths(self) -> None:
        for args in (["--domain", "--help"], ["--strict=f", "--help"],
                     ["--max-states", "bad", "-h"], ["--help=x"]):
            with self.subTest(args=args):
                self.assertEqual(run_cli("structure", *args).returncode, 2)
        for value in ("1_0", "+10"):
            with self.subTest(value=value):
                proc = run_cli("structure", "./examples/refine/design.xry", "--checks", "none",
                               "--max-states", "0", "--max-states", value)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(proc.stdout.startswith(f"[structure] Spec: {Path('examples/refine/design.xry')}\n"))

    def test_vacuous_xry_and_dsl_exit_3(self) -> None:
        vac_xry = _write_file(
            self.tmp,
            "vac.xry",
            "mode bmc\nsteps 1\nvar a\ninit a\nrule not a\naction step: a => next.a\nforbid false\n",
        )
        proc = run_cli("structure", str(vac_xry))
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(
            result_line(proc.stdout, STRUCTURE_RESULT_PREFIX),
            "VACUOUS (init + assume/rule is unsatisfiable)",
        )

        vac_dsl = _write_file(
            self.tmp,
            "vac.dsl",
            "states s0, s1\ninitial s0\nassume state != s0\ntransition go: s0 -> s1\nforbid false\n",
        )
        proc_d = run_cli("structure", str(vac_dsl), "--domain", "state_machine")
        self.assertEqual(proc_d.returncode, 3, proc_d.stdout + proc_d.stderr)
        self.assertEqual(
            result_line(proc_d.stdout, STRUCTURE_RESULT_PREFIX),
            "VACUOUS (init + assume/rule is unsatisfiable)",
        )

    def test_bad_drat_proof_rejected_exit_4(self) -> None:
        spec_xry = _write_file(
            self.tmp,
            "ok.xry",
            "mode bmc\nsteps 1\nvar a\ninit not a\naction set_a: not a => next.a\naction stay: a => next.a\nforbid false\n",
        )
        # 1. Real xiryu-kernel rejecting a bogus DRAT proof ("0\n") emitted by a faulty solver on a structural UNSAT check
        calls_file = self.tmp / "calls"
        bad_solver = _write_exe(
            self.tmp,
            "bad_cadical.py",
            (
                f"#!{sys.executable}\n"
                "import os, subprocess, sys\n"
                f"seen = {str(calls_file)!r}\n"
                "first = not os.path.exists(seen)\n"
                "open(seen, 'a').write('x')\n"
                "if first:\n"
                f"    r = subprocess.run([{cadical_path()!r}] + sys.argv[1:], capture_output=True)\n"
                "    sys.stdout.buffer.write(r.stdout)\n"
                "    sys.exit(r.returncode)\n"
                "open(sys.argv[-1], 'w').write('999999 0\\n')\n"
                "sys.exit(20)\n"
            ),
        )
        env = os.environ.copy()
        env["XIRYU_CADICAL"] = str(bad_solver)
        proc = run_cli("structure", str(spec_xry), env=env, solver_marker=calls_file)
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, STRUCTURE_RESULT_PREFIX), "REJECTED")

        # 1b. Empty-clause-only DRAT proof ("0\n") on a multi-step resolution CNF -> REJECTED (exit 4)
        calls_file2 = self.tmp / "calls2"
        empty_clause_solver = _write_exe(
            self.tmp,
            "empty_drat_cadical.py",
            (
                f"#!{sys.executable}\n"
                "import os, subprocess, sys\n"
                f"seen = {str(calls_file2)!r}\n"
                "first = not os.path.exists(seen)\n"
                "open(seen, 'a').write('x')\n"
                "if first:\n"
                f"    r = subprocess.run([{cadical_path()!r}] + sys.argv[1:], capture_output=True)\n"
                "    sys.stdout.buffer.write(r.stdout)\n"
                "    sys.exit(r.returncode)\n"
                "open(sys.argv[-1], 'w').write('0\\n')\n"
                "sys.exit(20)\n"
            ),
        )
        res_spec = _write_file(
            self.tmp,
            "res_unsat.xry",
            (
                "mode bmc\nsteps 1\nvar a\nvar b\ninit not a and not b\n"
                "action p1: a and b => next.a\n"
                "action p2: a and not b => next.a\n"
                "action p3: not a and b => next.a\n"
                "action p4: not a and not b => next.a\n"
                "forbid false\n"
            ),
        )
        env2 = os.environ.copy()
        env2["XIRYU_CADICAL"] = str(empty_clause_solver)
        proc_empty = run_cli("structure", str(res_spec), "--checks", "coverage", env=env2, solver_marker=calls_file2)
        self.assertEqual(proc_empty.returncode, 4, proc_empty.stdout + proc_empty.stderr)
        self.assertEqual(result_line(proc_empty.stdout, STRUCTURE_RESULT_PREFIX), "REJECTED")

        # 2. Fake kernel exiting 0 WITHOUT "VERIFIED" in stdout -> still REJECTED (exit 4)!
        silent_kernel = _write_exe(
            self.tmp,
            "silent_kernel.sh",
            speaks_protocol("#!/bin/sh\necho 'OK_NO_MAGIC_WORD'\nexit 0\n"),
        )
        with mock.patch.object(runner, "KERNEL_BIN", silent_kernel):
            res = structure_audit.audit_structure(spec_xry)
        self.assertEqual(res.exit_code, 4)
        self.assertEqual(res.status, "REJECTED")

        # 3. Bad DRAT during `--domain` check -> REJECTED (exit 4)
        spec_dsl = _write_file(
            self.tmp,
            "ok.dsl",
            "states s0, s1\ninitial s0\ntransition go: s0 -> s1\ntransition stay: s1 -> s1\nforbid false\n",
        )
        rej_kernel = _write_exe(
            self.tmp,
            "rej_kernel.sh",
            speaks_protocol("#!/bin/sh\necho 'REJECTED: corrupted proof' >&2\nexit 1\n"),
        )
        with mock.patch.object(runner, "KERNEL_BIN", rej_kernel):
            res_d = structure_audit.audit_structure(spec_dsl, domain="state_machine")
        self.assertEqual(res_d.exit_code, 4)
        self.assertEqual(res_d.status, "REJECTED")

    def test_invalid_sat_model_from_solver_is_error_exit_2(self) -> None:
        spec_xry = _write_file(
            self.tmp,
            "s.xry",
            "mode bmc\nsteps 1\nvar a\ninit a\naction step: a => next.a\nforbid false\n",
        )
        # Claims SAT with a=false (`v -1 0`), which falsifies `init a` (`1 0`)!
        liar_solver = _write_exe(
            self.tmp,
            "liar.sh",
            "#!/bin/sh\necho 's SATISFIABLE'\necho 'v -1 0'\nexit 10\n",
        )
        env = os.environ.copy()
        env["XIRYU_CADICAL"] = str(liar_solver)
        proc = run_cli("structure", str(spec_xry), env=env)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("[xiryu] ERROR:", proc.stderr)
        self.assertIn("falsifies clause", proc.stderr)

    def test_failed_domain_tv_and_python_dsfl_exit_2(self) -> None:
        spec_dsl = _write_file(
            self.tmp,
            "ok.dsl",
            "states s0, s1\ninitial s0\ntransition go: s0 -> s1\nforbid false\n",
        )
        # Unknown `--domain` must exit 2 cleanly
        proc_unk = run_cli("structure", str(spec_dsl), "--domain", "nonexistent_domain")
        self.assertEqual(proc_unk.returncode, 2, proc_unk.stdout + proc_unk.stderr)
        self.assertIn("unknown domain", proc_unk.stderr)

        # Mocked 1-step TV failure -> fail-closed exit 2 (both declarative and Python DSFL paths)
        fake_fail = domain_tv.TVResult(domain_tv.TV_FAIL, "simulated translator bug")
        with mock.patch.object(domain_tv, "validate_translation", return_value=fake_fail):
            with self.assertRaises(runner.XiryuError):
                structure_audit.audit_structure(spec_dsl, domain="state_machine")

        with mock.patch.object(
            domain_engine,
            "translate_domain_spec_gated",
            return_value=("mode bmc\nsteps 1\nvar x\ninit not x\naction a: not x => next.x\nforbid x\n", fake_fail, True),
        ):
            with self.assertRaises(runner.XiryuError):
                structure_audit.audit_structure(spec_dsl, domain="sql_migration")

    def test_invalid_cli_flags_and_expressions_exit_2(self) -> None:
        spec_xry = _write_file(
            self.tmp,
            "base.xry",
            (
                "mode bmc\nsteps 1\nvar flag_a\nint c 0..2\nint d 0..3\nenum e1 = x | y\nenum e2 = x | z\n"
                "init not flag_a and c==0 and d==0 and e1==x and e2==x\n"
                "action a1: c < 2 => next.c == c + 1\nforbid false\n"
            ),
        )
        bad_invocations = [
            ["--max-states", "0"],
            ["--max-states", "-3"],
            ["--checks", "bogus"],
            ["--checks", ""],
            ["--checks", "coverage,"],
            ["--checks", "none,coverage"],
            ["--actions", "no_such_action"],
            ["--actions", "a1,"],
            ["--terminal", "next.flag_a"],
            ["--terminal", "unchanged(flag_a)"],
            ["--terminal", "havoc(flag_a)"],
            ["--terminal", "undeclared_var"],
            ["--conserve", "next.c"],
            ["--conserve", "flag_a"],
            ["--monotone", "next.c"],
            ["--monotone", "next.flag_a"],
            ["--monotone", "undeclared_var"],
            ["--symmetry", ""],
            ["--symmetry", "c"],
            ["--symmetry", "c:c"],
            ["--symmetry", "c:d"],  # mismatched int range 0..2 vs 0..3
            ["--symmetry", "flag_a:c"],  # bool vs int
            ["--symmetry", "e1:e2"],  # mismatched enum values
        ]
        for extra in bad_invocations:
            with self.subTest(extra=extra):
                proc = run_cli("structure", str(spec_xry), *extra)
                self.assertEqual(proc.returncode, 2, f"{extra}: {proc.stdout}\n{proc.stderr}")
                self.assertNotIn("Traceback", proc.stderr)


@requires_cadical
@requires_kernel
class StructuralPillarsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pillar1_coverage_covered_holes_and_syntactic_guard_deadlock(self) -> None:
        # 1. Covered with repeatable --terminal (done_ok or done_cancel)
        dsl = _write_file(
            self.tmp,
            "cov.dsl",
            (
                "states draft, review, done_ok, done_cancel\ninitial draft\n"
                "transition submit: draft -> review\n"
                "transition approve: review -> done_ok\n"
                "transition cancel: review -> done_cancel\n"
                "forbid false\n"
            ),
        )
        p_ok = run_cli(
            "structure",
            str(dsl),
            "--domain",
            "state_machine",
            "--checks",
            "coverage",
            "--terminal",
            "state == done_ok",
            "--terminal",
            "state == done_cancel",
            "--strict",
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertIn("COVERED (1-state DRAT-certified)", p_ok.stdout)
        self.assertIn("0 reachable deadlocks", p_ok.stdout)

        # 2. Missing `--terminal state == done_cancel` creates a reachable HOLE
        p_hole_adv = run_cli(
            "structure",
            str(dsl),
            "--domain",
            "state_machine",
            "--checks",
            "coverage",
            "--terminal",
            "state == done_ok",
        )
        self.assertEqual(p_hole_adv.returncode, 0, p_hole_adv.stdout + p_hole_adv.stderr)
        self.assertIn("HOLE (witness s0 [reachable]", p_hole_adv.stdout)
        self.assertIn('"state": "done_cancel"', p_hole_adv.stdout)

        p_hole_strict = run_cli(
            "structure",
            str(dsl),
            "--domain",
            "state_machine",
            "--checks",
            "coverage",
            "--terminal",
            "state == done_ok",
            "--strict",
        )
        self.assertEqual(p_hole_strict.returncode, 1, p_hole_strict.stdout + p_hole_strict.stderr)
        self.assertEqual(result_line(p_hole_strict.stdout, STRUCTURE_RESULT_PREFIX), "FAIL")

        # 3. Syntactic guard `true` covers all states, yet `next.c == c + 1` at `c == 2` is a reachable deadlock!
        hidden_dl = _write_file(
            self.tmp,
            "hidden_dl.xry",
            "mode bmc\nsteps 3\nint c 0..2\ninit c == 0\naction inc: true => next.c == c + 1\nforbid false\n",
        )
        p_dl = run_cli("structure", str(hidden_dl), "--checks", "coverage", "--strict")
        self.assertEqual(p_dl.returncode, 1, p_dl.stdout + p_dl.stderr)
        self.assertIn("COVERED (1-state DRAT-certified)", p_dl.stdout)
        self.assertIn("REACHABLE DEADLOCK", p_dl.stdout)
        self.assertIn("hold syntactically but have 0 valid post-states", p_dl.stdout)

        # 4. Unreachable HOLE is explicitly annotated `[unreachable from init]`
        unreach_hole = _write_file(
            self.tmp,
            "unreach_hole.xry",
            (
                "mode bmc\nsteps 1\nenum s = init_s | done_s | orphan_s\n"
                "init s == init_s\n"
                "action finish: s == init_s => next.s == done_s\n"
                "forbid false\n"
            ),
        )
        p_uh = run_cli("structure", str(unreach_hole), "--checks", "coverage", "--terminal", "s == done_s")
        self.assertEqual(p_uh.returncode, 0, p_uh.stdout + p_uh.stderr)
        self.assertIn("HOLE (witness s0 [unreachable from init]", p_uh.stdout)
        self.assertIn('"s": "orphan_s"', p_uh.stdout)

        # 5. Raw `trans`-only spec reports coverage N/A
        raw_xry = _write_file(
            self.tmp,
            "raw.xry",
            "mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a\nforbid false\n",
        )
        p_raw = run_cli("structure", str(raw_xry), "--checks", "coverage", "--strict")
        self.assertEqual(p_raw.returncode, 0, p_raw.stdout + p_raw.stderr)
        self.assertIn("coverage: N/A (no named actions", p_raw.stdout)

    def test_pillar2_determinism_disjoint_confluent_conflict_and_havoc(self) -> None:
        spec = _write_file(
            self.tmp,
            "det.xry",
            (
                "mode bmc\nsteps 2\nenum st = a | b | c\nvar flag\n"
                "init st == a and not flag\n"
                "action to_b_1: st == a => next.st == b and next.flag\n"
                "action to_b_2: st == a and not flag => next.st == b and next.flag\n"
                "action to_c: st == a => next.st == c\n"
                "action wild: st == b => havoc(flag)\n"
                "forbid false\n"
            ),
        )
        # Full determinism report (advisory mode exits 0)
        p_adv = run_cli("structure", str(spec), "--checks", "determinism")
        self.assertEqual(p_adv.returncode, 0, p_adv.stdout + p_adv.stderr)
        self.assertIn("action to_b_1: DETERMINISTIC", p_adv.stdout)
        self.assertIn("action wild: NON-DETERMINISTIC", p_adv.stdout)
        self.assertIn("pair (to_b_1, to_b_2): CONFLUENT OVERLAP", p_adv.stdout)
        self.assertIn("pair (to_b_1, to_c): CONFLICT", p_adv.stdout)
        self.assertIn("pair (to_b_1, wild): DISJOINT", p_adv.stdout)

        # Filtering to `(to_b_1, to_b_2)` passes `--strict` because confluent overlap has 0 conflict!
        p_conf_ok = run_cli(
            "structure",
            str(spec),
            "--checks",
            "determinism",
            "--actions",
            "to_b_1,to_b_2",
            "--strict",
        )
        self.assertEqual(p_conf_ok.returncode, 0, p_conf_ok.stdout + p_conf_ok.stderr)

        # Including `to_c` or `wild` fails `--strict`
        p_conf_fail = run_cli(
            "structure",
            str(spec),
            "--checks",
            "determinism",
            "--actions",
            "to_b_1,to_c",
            "--strict",
        )
        self.assertEqual(p_conf_fail.returncode, 1, p_conf_fail.stdout + p_conf_fail.stderr)

    def test_pillar3_and_pillar4_semilattice_idempotence_and_commutativity(self) -> None:
        dsl = _write_file(
            self.tmp,
            "api.dsl",
            (
                "mode bmc\nsteps 2\n"
                "flags key_a, key_b, dedup_tok\nint balance 0..4\nint reg 0..2\n"
                "action put_a: true => next.key_a\n"
                "action put_b: true => next.key_b\n"
                "action credit_once: not dedup_tok and balance < 4 => next.dedup_tok and next.balance == balance + 1\n"
                "action inc_bal: balance < 4 => next.balance == balance + 1\n"
                "action write_1: true => next.reg == 1\n"
                "action write_2: true => next.reg == 2\n"
                "action need_a_then_b: key_a => next.key_b\n"
                "forbid false\n"
            ),
        )
        p_all = run_cli("structure", str(dsl), "--domain", "protocol", "--checks", "idempotence,commutativity")
        self.assertEqual(p_all.returncode, 0, p_all.stdout + p_all.stderr)
        # Idempotence: stutter vs dedup-guarded vs non-idempotent
        self.assertIn("action put_a: IDEMPOTENT (stutter: put_a(put_a(s)) == put_a(s), DRAT-certified)", p_all.stdout)
        self.assertIn("action put_b: IDEMPOTENT (stutter: put_b(put_b(s)) == put_b(s), DRAT-certified)", p_all.stdout)
        self.assertIn(
            "action credit_once: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)",
            p_all.stdout,
        )
        self.assertIn("action inc_bal: NON-IDEMPOTENT", p_all.stdout)
        # Commutativity: commutes vs diamond-safe vs divergent state
        self.assertIn(
            "pair (put_a, put_b): COMMUTES (diamond + universal enablement, DRAT-certified)",
            p_all.stdout,
        )
        self.assertIn("pair (write_1, write_2): NON-COMMUTATIVE (divergent state:", p_all.stdout)
        self.assertIn("pair (put_a, need_a_then_b): DIAMOND-SAFE (order-dependent enablement:", p_all.stdout)

        # CI strict semilattice assertion on `put_a,put_b` -> PASS (exit 0)
        p_semi_ok = run_cli(
            "structure",
            str(dsl),
            "--domain",
            "protocol",
            "--checks",
            "idempotence,commutativity",
            "--actions",
            "put_a,put_b",
            "--strict",
        )
        self.assertEqual(p_semi_ok.returncode, 0, p_semi_ok.stdout + p_semi_ok.stderr)

        # Strict commutativity on `write_1,write_2` (divergent) or `put_a,need_a_then_b` (order-dependent) -> FAIL (exit 1)
        for bad_pair in ("write_1,write_2", "put_a,need_a_then_b"):
            with self.subTest(pair=bad_pair):
                p_bad = run_cli(
                    "structure",
                    str(dsl),
                    "--domain",
                    "protocol",
                    "--checks",
                    "commutativity",
                    "--actions",
                    bad_pair,
                    "--strict",
                )
                self.assertEqual(p_bad.returncode, 1, p_bad.stdout + p_bad.stderr)

    def test_commutativity_over_16_actions_caps_cleanly_until_filtered(self) -> None:
        acts = "\n".join(f"action a{i}: true => next.x" for i in range(18))
        many = _write_file(
            self.tmp,
            "many18.xry",
            f"mode bmc\nsteps 1\nvar x\ninit not x\n{acts}\nforbid false\n",
        )
        p_cap = run_cli("structure", str(many), "--checks", "commutativity")
        self.assertEqual(p_cap.returncode, 0, p_cap.stdout + p_cap.stderr)
        self.assertIn("SKIPPED (spec has 18 > 16 actions", p_cap.stdout)

        p_filt = run_cli("structure", str(many), "--checks", "commutativity", "--actions", "a0,a1", "--strict")
        self.assertEqual(p_filt.returncode, 0, p_filt.stdout + p_filt.stderr)
        self.assertIn("pair (a0, a1): COMMUTES", p_filt.stdout)

    def test_pillar5_scc_traps_truncation_and_deep_iterative_tarjan(self) -> None:
        # 1. Multi-state livelock Trap SCC caught with `--terminal`
        trap_dsl = _write_file(
            self.tmp,
            "trap.dsl",
            (
                "states start, retry_a, retry_b, done\ninitial start\n"
                "transition ok: start -> done\n"
                "transition fail: start -> retry_a\n"
                "transition ping: retry_a -> retry_b\n"
                "transition pong: retry_b -> retry_a\n"
                "forbid false\n"
            ),
        )
        p_trap_adv = run_cli(
            "structure",
            str(trap_dsl),
            "--domain",
            "state_machine",
            "--checks",
            "scc",
            "--terminal",
            "state == done",
        )
        self.assertEqual(p_trap_adv.returncode, 0, p_trap_adv.stdout + p_trap_adv.stderr)
        self.assertIn("trap_sccs=1", p_trap_adv.stdout)
        self.assertIn("TRAP SCC (2-state absorbing livelock cycle)", p_trap_adv.stdout)

        p_trap_strict = run_cli(
            "structure",
            str(trap_dsl),
            "--domain",
            "state_machine",
            "--checks",
            "scc",
            "--terminal",
            "state == done",
            "--strict",
        )
        self.assertEqual(p_trap_strict.returncode, 1, p_trap_strict.stdout + p_trap_strict.stderr)

        # Adding an escape `retry_b -> done` eliminates the Trap SCC!
        fixed_dsl = _write_file(
            self.tmp,
            "fixed.dsl",
            trap_dsl.read_text(encoding="utf-8") + "transition recover: retry_b -> done\n",
        )
        p_fixed = run_cli(
            "structure",
            str(fixed_dsl),
            "--domain",
            "state_machine",
            "--checks",
            "scc",
            "--terminal",
            "state == done",
            "--strict",
        )
        self.assertEqual(p_fixed.returncode, 0, p_fixed.stdout + p_fixed.stderr)
        self.assertIn("trap_sccs=0", p_fixed.stdout)

        # 2. Truncated BFS never claims complete 0 traps/deadlocks, and fails `--strict`
        p_trunc = run_cli(
            "structure",
            str(fixed_dsl),
            "--domain",
            "state_machine",
            "--checks",
            "scc",
            "--max-states",
            "2",
            "--strict",
        )
        self.assertEqual(p_trunc.returncode, 1, p_trunc.stdout + p_trunc.stderr)
        self.assertIn("TRUNCATED at --max-states=2", p_trunc.stdout)
        self.assertIn("(incomplete)", p_trunc.stdout)

        # 3. Direct iterative Tarjan SCC test on a 15,000-node deep chain (>> recursionlimit=1000)
        n_deep = 15_000
        deep_adj = [[i + 1] for i in range(n_deep - 1)] + [[n_deep - 2]]  # 2-node bottom cycle at tail
        sccs = structure_audit.iterative_tarjan_scc(n_deep, deep_adj)
        self.assertEqual(len(sccs), n_deep - 1)
        self.assertEqual(sorted(sccs[0]), [n_deep - 2, n_deep - 1])

        # 4. End-to-end CLI SCC audit on a 2,500-state linear counter chain (> Python 1000 recursion limit)
        chain_xry = _write_file(
            self.tmp,
            "deep_chain.xry",
            (
                "mode bmc\nsteps 1\nint hi 0..49\nint lo 0..49\n"
                "init hi == 0 and lo == 0\n"
                "action inc_lo: lo < 49 => next.lo == lo + 1\n"
                "action carry: lo == 49 and hi < 49 => next.lo == 0 and next.hi == hi + 1\n"
                "forbid false\n"
            ),
        )
        p_deep = run_cli(
            "structure",
            str(chain_xry),
            "--checks",
            "scc",
            "--terminal",
            "hi == 49 and lo == 49",
            "--strict",
        )
        self.assertEqual(p_deep.returncode, 0, p_deep.stdout + p_deep.stderr)
        self.assertIn("reachable_states=2500, scc_count=2500, bottom_sccs=1, deadlocks=0, trap_sccs=0", p_deep.stdout)


@requires_cadical
@requires_kernel
class AlgebraicObligationsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_conserve_and_monotone_pass_and_fail(self) -> None:
        # 3-account escrow with range 0..10 (11^6 > 4096 combinations -> exercises linear partial-sum CNF adder!)
        ledger_dsl = _write_file(
            self.tmp,
            "ledger.dsl",
            (
                "mode bmc\nsteps 2\n"
                "int acct_a 0..10\nint acct_b 0..10\nint escrow 0..10\nint settled_cnt 0..5\nflags frozen\n"
                "init acct_a == 5 and acct_b == 5 and escrow == 0 and settled_cnt == 0 and not frozen\n"
                "assume acct_a + acct_b + escrow == 10\n"
                "action lock_a: not frozen and acct_a > 0 and escrow < 10 => "
                "next.acct_a == acct_a - 1 and next.escrow == escrow + 1\n"
                "action settle_b: escrow > 0 and acct_b < 10 and settled_cnt < 5 => "
                "next.escrow == escrow - 1 and next.acct_b == acct_b + 1 and next.settled_cnt == settled_cnt + 1\n"
                "action freeze: not frozen => next.frozen\n"
                "forbid false\n"
            ),
        )
        p_ok = run_cli(
            "structure",
            str(ledger_dsl),
            "--domain",
            "protocol",
            "--checks",
            "none",
            "--conserve",
            "acct_a + acct_b + escrow",
            "--monotone",
            "settled_cnt",
            "--monotone",
            "frozen",
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertIn("CONSERVED: acct_a + acct_b + escrow (1-step inductive DRAT)", p_ok.stdout)
        self.assertIn("MONOTONE (>=): settled_cnt (1-step inductive DRAT)", p_ok.stdout)
        self.assertIn("MONOTONE (latch: true -> true): frozen (1-step inductive DRAT)", p_ok.stdout)

        # Breaking conservation & monotonicity ALWAYS exits 1 even without --strict!
        leaky_xry = _write_file(
            self.tmp,
            "leaky.xry",
            (
                "mode bmc\nsteps 1\nint a 0..4\nint b 0..4\nvar latched\n"
                "init a == 2 and b == 2 and not latched\n"
                "action leak: a > 0 => next.a == a - 1\n"
                "action unlatch: latched => not next.latched\n"
                "forbid false\n"
            ),
        )
        p_fail_c = run_cli("structure", str(leaky_xry), "--checks", "none", "--conserve", "a + b")
        self.assertEqual(p_fail_c.returncode, 1, p_fail_c.stdout + p_fail_c.stderr)
        self.assertIn("VIOLATION (conserve): a + b (action leak:", p_fail_c.stdout)
        self.assertEqual(result_line(p_fail_c.stdout, STRUCTURE_RESULT_PREFIX), "FAIL")

        p_fail_m_int = run_cli("structure", str(leaky_xry), "--checks", "none", "--monotone", "a")
        self.assertEqual(p_fail_m_int.returncode, 1, p_fail_m_int.stdout + p_fail_m_int.stderr)
        self.assertIn("VIOLATION (monotone): a (action leak:", p_fail_m_int.stdout)

        p_fail_m_bool = run_cli("structure", str(leaky_xry), "--checks", "none", "--monotone", "latched")
        self.assertEqual(p_fail_m_bool.returncode, 1, p_fail_m_bool.stdout + p_fail_m_bool.stderr)
        self.assertIn("VIOLATION (monotone): latched (action unlatch: true -> false", p_fail_m_bool.stdout)

    def test_symmetry_equivariance_and_all_four_component_breaks(self) -> None:
        # 1. Symmetric 2-node cluster pool `.dsl` (testing both field pairs and whole-slot shorthand `nodes[0]:nodes[1]`)
        sym_dsl = _write_file(
            self.tmp,
            "sym_pool.dsl",
            (
                "mode induction\nsteps 1\n"
                "pool nodes 2 {\n"
                "  leader: bool = false\n"
                "  votes: int 0..2 = 0\n"
                "}\n"
                "assume not (nodes[0].leader and nodes[1].leader)\n"
                "action vote(n in nodes): n.votes < 2 => next(n.votes) == n.votes + 1\n"
                "action elect(n in nodes): n.votes == 2 and forall(m in nodes: not m.leader) => next(n.leader)\n"
                "single_leader nodes\n"
            ),
        )
        for sym_arg in (
            "nodes[0].leader:nodes[1].leader,nodes[0].votes:nodes[1].votes",
            "nodes[0]:nodes[1]",
        ):
            with self.subTest(sym_arg=sym_arg):
                p_sym = run_cli(
                    "structure",
                    str(sym_dsl),
                    "--domain",
                    "cluster",
                    "--checks",
                    "none",
                    "--symmetry",
                    sym_arg,
                )
                self.assertEqual(p_sym.returncode, 0, p_sym.stdout + p_sym.stderr)
                self.assertIn(f"SYMMETRIC: {sym_arg} (1-step DRAT equivariant)", p_sym.stdout)

        # 2. Verify each of the 4 components (`Assume`, `Init`, `Trans`, `Property`) catches asymmetry with exit 1
        base_lines = {
            "head": "mode bmc\nsteps 1\nvar a\nvar b\n",
            "init": "init not a and not b\n",
            "rule": "rule not (a and b)\n",
            "act": "action take_a: not a and not b => next.a\naction take_b: not a and not b => next.b\n",
            "prop": "forbid a and b\n",
        }
        mutations = [
            ("Assume", {**base_lines, "rule": "rule not a\n"}),
            ("Init", {**base_lines, "init": "init a and not b\n"}),
            ("Trans", {**base_lines, "act": "action take_a: not a and not b => next.a\n"}),
            ("Property", {**base_lines, "prop": "forbid a\n"}),
        ]
        for expected_comp, parts in mutations:
            with self.subTest(component=expected_comp):
                fpath = _write_file(
                    self.tmp,
                    f"asym_{expected_comp}.xry",
                    parts["head"] + parts["init"] + parts["rule"] + parts["act"] + parts["prop"],
                )
                proc = run_cli("structure", str(fpath), "--checks", "none", "--symmetry", "a:b")
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(f"ASYMMETRIC: a:b (component {expected_comp}:", proc.stdout)
                self.assertEqual(result_line(proc.stdout, STRUCTURE_RESULT_PREFIX), "FAIL")

    def test_nondet_commutativity_reactive_scc_workflow_queue_ltl_and_stutter_domain(self) -> None:
        # 1. Non-deterministic action (`havoc`) in commutativity
        nd_xry = _write_file(
            self.tmp,
            "nd_comm.xry",
            (
                "mode bmc\nsteps 1\nvar a\nvar b\ninit not a and not b\n"
                "action set_a: true => next.a\n"
                "action rnd_b: true => havoc(b)\n"
                "forbid false\n"
            ),
        )
        p_nd = run_cli("structure", str(nd_xry), "--checks", "commutativity", "--strict")
        self.assertEqual(p_nd.returncode, 1, p_nd.stdout + p_nd.stderr)
        self.assertIn("NON-COMMUTATIVE (non-deterministic action: rnd_b", p_nd.stdout)

        # 2. Eternal reactive ergodic SCC without --terminal passes --strict, whereas non-initial sink trap fails --strict
        ergodic = _write_file(
            self.tmp,
            "ergodic.xry",
            (
                "mode ltl_complete\nsteps 2\nvar busy\ninit not busy\n"
                "action start: not busy => next.busy\n"
                "action stop: busy => not next.busy\n"
                "weak_fair start\nweak_fair stop\n"
                "always_eventually busy -> not busy\n"
            ),
        )
        p_erg = run_cli("structure", str(ergodic), "--checks", "coverage,scc", "--strict")
        self.assertEqual(p_erg.returncode, 0, p_erg.stdout + p_erg.stderr)
        self.assertIn("trap_sccs=0", p_erg.stdout)
        self.assertIn("absorbing ergodic bottom SCC", p_erg.stdout)

        sink_no_term = _write_file(
            self.tmp,
            "sink_no_term.xry",
            (
                "mode bmc\nsteps 2\nenum s = init_s | stuck_s\ninit s == init_s\n"
                "action enter_trap: s == init_s => next.s == stuck_s\n"
                "action spin: s == stuck_s => next.s == stuck_s\n"
                "forbid false\n"
            ),
        )
        p_sink = run_cli("structure", str(sink_no_term), "--checks", "scc", "--strict")
        self.assertEqual(p_sink.returncode, 1, p_sink.stdout + p_sink.stderr)
        self.assertIn("TRAP SCC (1-state absorbing self-loop)", p_sink.stdout)

        # 3. Workflow domain with roles/users/records + Queue conservation in cluster domain + custom stutter=true domain
        wf_dsl = _write_file(
            self.tmp,
            "wf.dsl",
            (
                "states draft, approved\ninitial draft\n"
                "roles reviewer\nuser alice: reviewer\nuser bob: reviewer\nrecords approver\n"
                "transition approve: draft -> approved by reviewer record approver\n"
                "forbid state == approved and approver == none\n"
            ),
        )
        p_wf = run_cli(
            "structure",
            str(wf_dsl),
            "--domain",
            "workflow",
            "--terminal",
            "state == approved",
            "--actions",
            "approve",
        )
        self.assertEqual(p_wf.returncode, 0, p_wf.stdout + p_wf.stderr)
        self.assertIn("approve by alice", p_wf.stdout)
        self.assertIn("approve by bob", p_wf.stdout)

        q_dsl = _write_file(
            self.tmp,
            "q_cons.dsl",
            (
                "mode bmc\nsteps 2\n"
                "queue jobs cap 2 of (task)\nint pending_budget 0..2\nint done_cnt 0..2\n"
                "init pending_budget == 2 and done_cnt == 0\n"
                "action submit: when pending_budget > 0 enqueue jobs task dec pending_budget\n"
                "action worker: when done_cnt < 2 dequeue jobs task inc done_cnt\n"
                "forbid false\n"
            ),
        )
        p_q = run_cli(
            "structure",
            str(q_dsl),
            "--domain",
            "cluster",
            "--checks",
            "none",
            "--conserve",
            "pending_budget + jobs.len + done_cnt",
            "--monotone",
            "done_cnt",
        )
        self.assertEqual(p_q.returncode, 0, p_q.stdout + p_q.stderr)
        self.assertIn("CONSERVED: pending_budget + jobs.len + done_cnt", p_q.stdout)

        stut_toml = _write_file(
            self.tmp,
            "stut_dom.toml",
            (
                '[domain]\nname = "stut_dom"\nextends = "state_machine"\n'
                "[features]\nstutter = true\n"
            ),
        )
        stut_dsl = _write_file(
            self.tmp,
            "stut.dsl",
            "states a, b\ninitial a\ntransition step: a -> b\nforbid false\n",
        )
        # Even though schema has `stutter = true`, `b` has no user transition and is caught as HOLE unless `--terminal state == b`!
        p_stut_hole = run_cli(
            "structure",
            str(stut_dsl),
            "--domain",
            str(stut_toml),
            "--checks",
            "coverage",
            "--strict",
        )
        self.assertEqual(p_stut_hole.returncode, 1, p_stut_hole.stdout + p_stut_hole.stderr)
        self.assertIn("HOLE", p_stut_hole.stdout)
        p_stut_ok = run_cli(
            "structure",
            str(stut_dsl),
            "--domain",
            str(stut_toml),
            "--checks",
            "coverage,determinism,scc",
            "--terminal",
            "state == b",
            "--strict",
        )
        self.assertEqual(p_stut_ok.returncode, 0, p_stut_ok.stdout + p_stut_ok.stderr)


@requires_cadical
@requires_kernel
class RegressionAndMutantDefenseTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_b1_rule_and_bounds_blocked_commutativity_truncated_and_untruncated(self) -> None:
        # Reproducer t2.xry: `b;a` blocked at s0=(false,false) because `b` transitions to (false,true) violating `rule y -> x`.
        t2 = _write_file(
            self.tmp,
            "t2.xry",
            (
                "mode bmc\nsteps 1\nvar x\nvar y\n"
                "init not x and not y\nrule y -> x\n"
                "action a: true => next.x\naction b: true => next.y\nforbid false\n"
            ),
        )
        for extra in (
            ["--checks", "commutativity", "--strict"],
            ["--checks", "commutativity", "--max-states", "1", "--strict"],
        ):
            with self.subTest(extra=extra):
                p = run_cli("structure", str(t2), *extra)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(result_line(p.stdout, STRUCTURE_RESULT_PREFIX), "FAIL")
                self.assertNotIn("COMMUTES", p.stdout)
                self.assertIn(
                    'pair (a, b): DIAMOND-SAFE (order-dependent enablement: a;b enabled while b;a blocked at witness s0 [reachable] = {"x": false, "y": false}',
                    p.stdout,
                )

        # Syntactic guard `true` blocked by out-of-range `int` post-state even under `--max-states 1 --strict`
        bounds_asym = _write_file(
            self.tmp,
            "bounds_asym.xry",
            (
                "mode bmc\nsteps 1\nint c 0..1\nvar tag\n"
                "init c == 1 and not tag\n"
                "action dec_tag: c > 0 => next.c == c - 1 and next.tag\n"
                "action inc_unguarded: true => next.c == c + 1\n"
                "forbid false\n"
            ),
        )
        p_bnd = run_cli("structure", str(bounds_asym), "--checks", "commutativity", "--max-states", "1", "--strict")
        self.assertEqual(p_bnd.returncode, 1, p_bnd.stdout + p_bnd.stderr)
        self.assertNotIn("COMMUTES", p_bnd.stdout)
        self.assertIn("DIAMOND-SAFE (order-dependent enablement: dec_tag;inc_unguarded enabled while inc_unguarded;dec_tag blocked", p_bnd.stdout)

        # Reproducer t7.xry: unreachable state x==3 has order-dependent enablement (caught solely by symbolic DRAT check)
        t7 = _write_file(
            self.tmp,
            "t7.xry",
            (
                "mode bmc\nsteps 1\nint x 0..3\ninit x == 0\n"
                "action a: x == 3 => next.x == 0\n"
                "action b: x < 2 => next.x == x + 1\nforbid false\n"
            ),
        )
        p_t7 = run_cli("structure", str(t7), "--checks", "commutativity", "--strict")
        self.assertEqual(p_t7.returncode, 1, p_t7.stdout + p_t7.stderr)
        self.assertIn(
            'pair (a, b): DIAMOND-SAFE (order-dependent enablement: a;b enabled while b;a blocked at witness s0 [unreachable from init] = {"x": 3}',
            p_t7.stdout,
        )

    def test_b1_relational_commutativity_reachable_vs_truncated_fail_closed(self) -> None:
        # Relational deterministic action (`havoc(z)` pinned by `rule z <-> y`): not syntactically functional.
        rel_comm = _write_file(
            self.tmp,
            "rel_comm.xry",
            (
                "mode bmc\nsteps 1\nvar x\nvar y\nvar z\n"
                "init not x and not y and not z\n"
                "rule z <-> y\n"
                "action a: true => next.x\n"
                "action b: true => next.y and havoc(z)\n"
                "forbid false\n"
            ),
        )
        # Complete BFS verifies reachable enablement -> `COMMUTES (DRAT diamond + reachable enablement)`
        p_full = run_cli("structure", str(rel_comm), "--checks", "commutativity", "--strict")
        self.assertEqual(p_full.returncode, 0, p_full.stdout + p_full.stderr)
        self.assertIn("pair (a, b): COMMUTES (DRAT diamond + reachable enablement)", p_full.stdout)
        self.assertNotIn("universal enablement", p_full.stdout)

        # Truncated BFS (`--max-states 1`) MUST NOT report `COMMUTES`; fails `--strict` with exit 1!
        p_trunc_adv = run_cli("structure", str(rel_comm), "--checks", "commutativity", "--max-states", "1")
        self.assertEqual(p_trunc_adv.returncode, 0, p_trunc_adv.stdout + p_trunc_adv.stderr)
        self.assertNotIn("COMMUTES", p_trunc_adv.stdout)
        self.assertIn("pair (a, b): DIAMOND-SAFE (enablement unverified: BFS truncated at --max-states=1)", p_trunc_adv.stdout)

        p_trunc_strict = run_cli("structure", str(rel_comm), "--checks", "commutativity", "--max-states", "1", "--strict")
        self.assertEqual(p_trunc_strict.returncode, 1, p_trunc_strict.stdout + p_trunc_strict.stderr)
        self.assertEqual(result_line(p_trunc_strict.stdout, STRUCTURE_RESULT_PREFIX), "FAIL")

        # Adding `rule y -> x` blocks `b;a` at `s0 = init`, caught by complete BFS relational composition
        rel_blocked = _write_file(
            self.tmp,
            "rel_blocked.xry",
            (
                "mode bmc\nsteps 1\nvar x\nvar y\nvar z\n"
                "init not x and not y and not z\n"
                "rule y -> x\n"
                "rule z <-> y\n"
                "action a: true => next.x\n"
                "action b: true => next.y and havoc(z)\n"
                "forbid false\n"
            ),
        )
        p_rel_blk = run_cli("structure", str(rel_blocked), "--checks", "commutativity", "--strict")
        self.assertEqual(p_rel_blk.returncode, 1, p_rel_blk.stdout + p_rel_blk.stderr)
        self.assertIn(
            "pair (a, b): DIAMOND-SAFE (order-dependent enablement: a;b enabled while b;a blocked at witness s0 [reachable]",
            p_rel_blk.stdout,
        )

    def test_unexpanded_bfs_frontier_deadlock_safety_and_next_state_assume_in_bfs(self) -> None:
        # Reproducer t1.xry: 10-state ring has 0 deadlocks; truncating at --max-states 1 or 2 must NEVER claim a deadlock!
        t1 = _write_file(
            self.tmp,
            "t1.xry",
            (
                "mode bmc\nsteps 1\nint c 0..9\ninit c == 0\n"
                "action inc: c < 9 => next.c == c + 1\n"
                "action wrap: c == 9 => next.c == 0\nforbid false\n"
            ),
        )
        for ms in ("1", "2"):
            with self.subTest(max_states=ms):
                p_adv = run_cli("structure", str(t1), "--checks", "coverage,scc", "--max-states", ms)
                self.assertEqual(p_adv.returncode, 0, p_adv.stdout + p_adv.stderr)
                self.assertNotIn("REACHABLE DEADLOCK", p_adv.stdout)
                self.assertIn(f"deadlock search TRUNCATED at --max-states={ms} (0 deadlocks in explored prefix; incomplete)", p_adv.stdout)
                self.assertIn("deadlocks_in_prefix=0", p_adv.stdout)

                p_cov_strict = run_cli("structure", str(t1), "--checks", "coverage", "--max-states", ms, "--strict")
                self.assertEqual(p_cov_strict.returncode, 1, p_cov_strict.stdout + p_cov_strict.stderr)
                self.assertEqual(result_line(p_cov_strict.stdout, STRUCTURE_RESULT_PREFIX), "FAIL")

        # Reproducer t12.xry: (3,0) -> (2,1) -> (1,2) [true deadlock]. --max-states 1 or 2 must NOT flag (3,0) or (2,1).
        t12 = _write_file(
            self.tmp,
            "t12.xry",
            (
                "mode bmc\nsteps 1\nint x 0..3\nint y 0..2\ninit x == 3 and y == 0\n"
                "action mv: x > 0 => next.x == x - 1 and next.y == y + 1\nforbid false\n"
            ),
        )
        for ms in ("1", "2"):
            p_t12_tr = run_cli("structure", str(t12), "--checks", "coverage,scc", "--max-states", ms)
            self.assertNotIn("REACHABLE DEADLOCK", p_t12_tr.stdout)
            self.assertIn("deadlocks_in_prefix=0", p_t12_tr.stdout)
        p_t12_full = run_cli("structure", str(t12), "--checks", "coverage,scc")
        self.assertIn('REACHABLE DEADLOCK (1 state(s); first witness = {"x": 1, "y": 2}', p_t12_full.stdout)

        # Reproducer t4.xry: BFS MUST enforce next-state `rule s != b` (`M17`), making `s == a` a reachable deadlock!
        t4 = _write_file(
            self.tmp,
            "t4.xry",
            (
                "mode bmc\nsteps 1\nenum s = a | b | c\ninit s == a\nrule s != b\n"
                "action ab: s == a => next.s == b\naction cc: s == c => next.s == c\nforbid false\n"
            ),
        )
        p_t4 = run_cli("structure", str(t4), "--checks", "coverage,commutativity,scc")
        self.assertEqual(p_t4.returncode, 0, p_t4.stdout + p_t4.stderr)
        self.assertIn('REACHABLE DEADLOCK (1 state(s); first witness = {"s": "a"}', p_t4.stdout)
        self.assertIn("reachable_states=1, scc_count=1, bottom_sccs=1, deadlocks=1, trap_sccs=1", p_t4.stdout)
        self.assertIn(
            "pair (ab, cc): COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, DRAT-certified)",
            p_t4.stdout,
        )

    def test_multi_init_bottom_scc_mixed_idempotence_and_symbolic_assume(self) -> None:
        # Reproducer t11.xry: 2 initial states `(false,false)` and `(true,false)` in 2 disjoint ergodic bottom SCCs -> trap_sccs=0!
        t11 = _write_file(
            self.tmp,
            "t11.xry",
            (
                "mode bmc\nsteps 1\nvar x\nvar t\ninit not t\n"
                "action tick: true => (t -> not next.t) and (not t -> next.t)\nforbid false\n"
            ),
        )
        p_t11 = run_cli("structure", str(t11), "--checks", "scc", "--strict")
        self.assertEqual(p_t11.returncode, 0, p_t11.stdout + p_t11.stderr)
        self.assertIn("reachable_states=4, scc_count=2, bottom_sccs=2, deadlocks=0, trap_sccs=0", p_t11.stdout)
        self.assertNotIn("TRAP SCC", p_t11.stdout)

        # Multi-init spec where one initial branch stays in an initial cycle while the other enters a non-initial sink cycle -> trap_sccs=1
        multi_init_trap = _write_file(
            self.tmp,
            "multi_init_trap.xry",
            (
                "mode bmc\nsteps 1\nenum s = i1 | i2 | sink_a | sink_b\n"
                "init s == i1 or s == i2\n"
                "action stay2: s == i2 => next.s == i2\n"
                "action drop1: s == i1 => next.s == sink_a\n"
                "action ab: s == sink_a => next.s == sink_b\n"
                "action ba: s == sink_b => next.s == sink_a\n"
                "forbid false\n"
            ),
        )
        p_mit = run_cli("structure", str(multi_init_trap), "--checks", "scc", "--strict")
        self.assertEqual(p_mit.returncode, 1, p_mit.stdout + p_mit.stderr)
        self.assertIn("bottom_sccs=2, deadlocks=0, trap_sccs=1", p_mit.stdout)
        self.assertIn("TRAP SCC (2-state absorbing livelock cycle)", p_mit.stdout)

        # Reproducer t6.xry: stutters at x==1 (`0 -> 1 -> 1`) and disables repeat at x==3 (`2 -> 3`) -> mixed, NOT pure dedup-guarded!
        t6 = _write_file(
            self.tmp,
            "t6.xry",
            (
                "mode bmc\nsteps 1\nint x 0..3\ninit x == 0\n"
                "action a: x != 3 => (x == 0 -> next.x == 1) and (x == 1 -> next.x == 1) and (x == 2 -> next.x == 3)\n"
                "forbid false\n"
            ),
        )
        p_t6 = run_cli("structure", str(t6), "--checks", "idempotence", "--strict")
        self.assertEqual(p_t6.returncode, 0, p_t6.stdout + p_t6.stderr)
        self.assertIn("ALL IDEMPOTENT (stutter=0, dedup_guarded=0, mixed=1, non_idempotent=0)", p_t6.stdout)
        self.assertIn(
            "action a: IDEMPOTENT (mixed stutter/dedup-guarded: stutters when re-enabled, otherwise disabled, DRAT-certified)",
            p_t6.stdout,
        )
        self.assertNotIn("repeat disabled after first apply", p_t6.stdout)

        # Symbolic `rule`/`assume` enforcement (`M4`): coverage & conservation hold ONLY under `rule ok`
        rule_cov = _write_file(
            self.tmp,
            "rule_cov.xry",
            (
                "mode bmc\nsteps 1\nvar ok\nint a 0..2\nint b 0..2\n"
                "init ok and a == 1 and b == 1\n"
                "rule ok\n"
                "action keep: ok => next.a == a and next.b == b\n"
                "action bad_unreachable: not ok and a > 0 => next.a == a - 1\n"
                "forbid false\n"
            ),
        )
        p_rc = run_cli(
            "structure",
            str(rule_cov),
            "--checks",
            "coverage",
            "--actions",
            "keep",
            "--conserve",
            "a + b",
            "--strict",
        )
        self.assertEqual(p_rc.returncode, 0, p_rc.stdout + p_rc.stderr)
        self.assertIn("COVERED (1-state DRAT-certified)", p_rc.stdout)
        self.assertIn("CONSERVED: a + b (1-step inductive DRAT)", p_rc.stdout)

    def test_python_dsfl_sql_migration_and_approval_flow_structure_audit(self) -> None:
        env_cache = os.environ.get("XIRYU_CACHE_DIR", "").strip()
        reuse_env_cache = False
        if env_cache:
            try:
                st = os.lstat(env_cache)
                reuse_env_cache = stat.S_ISDIR(st.st_mode) and (st.st_mode & 0o777) == 0o700
            except OSError:
                reuse_env_cache = False
        if reuse_env_cache:
            cli_env = {**os.environ, "XIRYU_CACHE_DIR": env_cache}
        else:
            cache_dir = self.tmp / "gate_cache"
            cache_dir.mkdir(mode=0o700)
            os.chmod(cache_dir, 0o700)
            cli_env = {**os.environ, "XIRYU_CACHE_DIR": str(cache_dir)}

        # 1. Safe expand-contract migration reaches clean terminal `mig_pc == 3` with zero trap SCCs
        safe_sqlm = _write_file(
            self.tmp,
            "safe_expand.sqlm",
            (
                "dialect postgres\n"
                "table users {\n  col id pk default\n  col email not_null unique\n}\n"
                "release v1 {\n  reads: [users.id, users.email]\n  writes: [users.id, users.email]\n}\n"
                "release v2 {\n  reads: [users.id, users.email, users.bio]\n  writes: [users.id, users.email, users.bio]\n}\n"
                "migration {\n"
                "  add_column users.bio nullable\n"
                "  rolling_deploy v1 -> v2\n"
                "}\n"
            ),
        )
        term_ok = (
            "mig_pc == 3 and not err_rw and not err_null_constraint "
            "and not err_blocking_lock and not err_fk_integrity and not err_soft_delete"
        )
        p_safe = run_cli(
            "structure",
            "--domain",
            "sql_migration",
            "--checks",
            "scc",
            "--terminal",
            term_ok,
            "--monotone",
            "mig_pc",
            "--strict",
            str(safe_sqlm),
            env=cli_env,
            timeout=600,
        )
        self.assertEqual(p_safe.returncode, 0, p_safe.stdout + p_safe.stderr)
        self.assertIn("(domain: sql_migration, 1-step DRAT TV: PASS)", p_safe.stdout)
        self.assertIn("trap_sccs=0", p_safe.stdout)
        self.assertIn("MONOTONE (>=): mig_pc (1-step inductive DRAT)", p_safe.stdout)
        self.assertIn("[structure] Result: PASS", p_safe.stdout)

        # 2. Irreversible `drop_column` while rollback to v1 is allowed creates an absorbing error trap SCC!
        trap_sqlm = REPO / "domains" / "sql_migration" / "examples" / "rollback_after_drop_unsafe.sqlm"
        p_trap = run_cli(
            "structure",
            "--domain",
            "sql_migration",
            "--checks",
            "scc",
            "--terminal",
            term_ok,
            "--strict",
            str(trap_sqlm),
            env=cli_env,
            timeout=120,
        )
        self.assertEqual(p_trap.returncode, 1, p_trap.stdout + p_trap.stderr)
        self.assertIn("(domain: sql_migration, 1-step DRAT TV: PASS)", p_trap.stdout)
        self.assertIn("TRAP SCC", p_trap.stdout)
        self.assertIn("[structure] Result: FAIL", p_trap.stdout)

        # 3. Invalid `.sqlm` passed to `structure --domain sql_migration` fails closed with exit 2 (SPEC ERROR)
        bad_sqlm = _write_file(self.tmp, "bad.sqlm", "dialect bogus_engine\ntable t { col id pk }\n")
        p_bad = run_cli("structure", "--domain", "sql_migration", str(bad_sqlm), env=cli_env, timeout=120)
        self.assertEqual(p_bad.returncode, 2, p_bad.stdout + p_bad.stderr)
        self.assertIn("[xiryu] SPEC ERROR:", p_bad.stderr)

        # 4. Accepted Python DSFL `approval_flow` also works end-to-end under `structure --domain`
        # (using real translator + subprocess reference.semantics() + 1-step DRAT TV via xiryu-kernel)
        aflow_dir = REPO / "domains" / "approval_flow"
        aflow_safe = aflow_dir / "examples" / "safe_workflow.aflow"
        aflow_trans_src = (aflow_dir / "translator.py").read_text(encoding="utf-8")
        aflow_ref_src = (aflow_dir / "reference.py").read_text(encoding="utf-8")
        aflow_snap = domain_engine.DomainSnapshot(
            "approval_flow",
            aflow_trans_src,
            aflow_ref_src,
            domain_engine._load_module_from_source(aflow_trans_src, "_test_aflow_struct_trans"),
            None,
            tv_required=True,
        )
        with mock.patch.object(domain_engine, "_ensure_domain_accepted_impl", return_value=aflow_snap):
            res_aflow = structure_audit.audit_structure(
                aflow_safe,
                domain="approval_flow",
                checks="determinism,scc",
            )
        self.assertEqual(res_aflow.exit_code, 0, "\n".join(res_aflow.lines))
        self.assertEqual(res_aflow.status, "PASS")
        self.assertTrue(any("(domain: approval_flow, 1-step DRAT TV: PASS)" in ln for ln in res_aflow.lines))


# Issue #119: `structure` on `.xry` specs with maps / sets / indexed actions. The expectations below are
# enumerated by hand from the unexpanded spec (templates x keys, in declaration order), not read from the
# product's name tables.
_MAP_LOCKS = (
    "mode bmc\nsteps 3\nmap locked : alice | bob -> bool = false\nvar busy\ninit not busy\n"
    "action lock(k in locked): not locked[k] => next.locked[k]\n"
    "action unlock(k in locked): locked[k] => not next.locked[k]\n"
    "forbid locked[alice] and locked[bob] and busy\n"
)
_MAP_KEYS = ("alice", "bob")
_MAP_TEMPLATES = ("lock", "unlock")
# lock(x) / unlock(x) read and write only the cell locked[x]; `busy` is framed by every instance.
_MAP_INSTANCES = tuple((t, k) for t in _MAP_TEMPLATES for k in _MAP_KEYS)
_MAP_CELLS = {"busy", "locked[alice]", "locked[bob]"}
_STATE_RE = re.compile(r"\{[^{}]*\}")


def _public(inst: tuple[str, str]) -> str:
    return f"{inst[0]}({inst[1]})"


def _expected_pairs(insts: tuple[tuple[str, str], ...]) -> list[tuple[str, str, str, str]]:
    """(a, b, determinism, commutativity) per pair, from the read / write sets: instances on
    different keys touch disjoint cells (both enabled, so the determinism audit sees a conflict;
    the diamond closes); lock / unlock of one key have complementary guards."""
    out = []
    for i, a in enumerate(insts):
        for b in insts[i + 1:]:
            if a[1] != b[1]:
                out.append((_public(a), _public(b), "CONFLICT", "COMMUTES"))
            else:
                out.append((_public(a), _public(b), "DISJOINT", "DIAMOND-SAFE"))
    return out


@requires_cadical
@requires_kernel
class StructureMapsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.spec = _write_file(self.tmp, "locks.xry", _MAP_LOCKS)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assert_public_names(self, out: str, actions: set[str]) -> None:
        # Name fields only: action / pair labels and the keys of every witness state.
        named = set()
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.startswith("action "):
                named.add(stripped[len("action "):].split(": ", 1)[0])
            elif stripped.startswith("pair ("):
                a, b = stripped[len("pair ("):].split("): ", 1)[0].split(", ")
                named.update((a, b))
        self.assertEqual(named, actions, out)
        states = [json.loads(m.group(0)) for m in _STATE_RE.finditer(out)]
        for st in states:
            self.assertEqual(set(st), _MAP_CELLS, out)

    def test_audit_of_map_spec_per_public_name(self) -> None:
        proc = run_cli("structure", str(self.spec), "--checks", "determinism,idempotence,commutativity")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = proc.stdout
        actions = {_public(i) for i in _MAP_INSTANCES}
        self._assert_public_names(out, actions)
        for inst in _MAP_INSTANCES:
            self.assertIn(f"  action {_public(inst)}: DETERMINISTIC (DRAT-certified)\n", out)
            self.assertIn(f"  action {_public(inst)}: IDEMPOTENT (dedup-guarded", out)
        for a, b, det, comm in _expected_pairs(_MAP_INSTANCES):
            self.assertIn(f"  pair ({a}, {b}): {det} ", out)
            self.assertIn(f"  pair ({a}, {b}): {comm} ", out)
        # Every pair is listed once per pairwise check, in declaration order.
        pairs = [ln.split(":", 1)[0].strip() for ln in out.splitlines() if ln.startswith("  pair (")]
        want = [f"pair ({a}, {b})" for a, b, _, _ in _expected_pairs(_MAP_INSTANCES)]
        self.assertEqual(pairs, want + want)

    def test_actions_filter_by_public_instance_names(self) -> None:
        proc = run_cli("structure", str(self.spec), "--checks", "determinism,commutativity",
                       "--actions", "lock(alice),unlock(bob)")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        insts = (("lock", "alice"), ("unlock", "bob"))
        self._assert_public_names(proc.stdout, {_public(i) for i in insts})
        self.assertIn("(actions=2, disjoint=0, confluent_overlap=0, conflicts=1)", proc.stdout)
        for a, b, det, comm in _expected_pairs(insts):
            self.assertIn(f"  pair ({a}, {b}): {det} ", proc.stdout)
            self.assertIn(f"  pair ({a}, {b}): {comm} ", proc.stdout)
        # Two --actions options and spaces around names select the same instances.
        again = run_cli("structure", str(self.spec), "--checks", "determinism,commutativity",
                        "--actions", " lock(alice) ", "--actions", "unlock(bob)")
        self.assertEqual(again.stdout, proc.stdout)

    def test_symmetry_over_map_cells(self) -> None:
        sym = run_cli("structure", str(self.spec), "--checks", "none", "--symmetry", "locked[alice]:locked[bob]")
        self.assertEqual(sym.returncode, 0, sym.stdout + sym.stderr)
        self.assertIn("[structure] symmetry: SYMMETRIC: locked[alice]:locked[bob] (1-step DRAT equivariant)",
                      sym.stdout)
        # `forbid locked[alice]` breaks the swap in the Property component; sigma(s) swaps the two
        # cells' values and keeps `busy` (checked per public name).
        asym_spec = _write_file(self.tmp, "asym.xry", _MAP_LOCKS.replace(
            "forbid locked[alice] and locked[bob] and busy", "forbid locked[alice]"))
        asym = run_cli("structure", str(asym_spec), "--checks", "none", "--symmetry", "locked[alice]:locked[bob]")
        self.assertEqual(asym.returncode, 1, asym.stdout + asym.stderr)
        line = next(ln for ln in asym.stdout.splitlines() if "symmetry:" in ln)
        self.assertIn("ASYMMETRIC: locked[alice]:locked[bob] (component Property: ", line)
        s, sig = (json.loads(m.group(0)) for m in _STATE_RE.finditer(line))
        self.assertEqual(set(s), _MAP_CELLS)
        self.assertEqual(sig, {"busy": s["busy"], "locked[alice]": s["locked[bob]"], "locked[bob]": s["locked[alice]"]})
        self.assertNotEqual(s["locked[alice]"], s["locked[bob]"])
        # Integer keys, an enum-valued map and a template that writes only key 0: Trans is asymmetric.
        ints = _write_file(self.tmp, "ints.xry", (
            "mode bmc\nsteps 2\nmap c : 0..1 -> 0..2 = 0\nmap e : 0..1 -> lo | hi = lo\n"
            "action inc(k in c): c[k] < 2 => next.c[k] == c[k] + 1 and next.e[k] == hi\n"
            "action bump: c[0] == 0 => next.c[0] == 1\nforbid false\n"))
        both = run_cli("structure", str(ints), "--checks", "none", "--symmetry", "c[0]:c[1],e[0]:e[1]")
        self.assertEqual(both.returncode, 1, both.stdout + both.stderr)
        self.assertIn("ASYMMETRIC: c[0]:c[1],e[0]:e[1] (component Trans: ", both.stdout)
        for st in (json.loads(m.group(0)) for m in _STATE_RE.finditer(both.stdout)):
            self.assertEqual(set(st), {"c[0]", "c[1]", "e[0]", "e[1]"})

    def test_unresolvable_and_internal_names_exit_2(self) -> None:
        declared = "(declared: lock(alice), lock(bob), unlock(alice), unlock(bob))"
        for args, msg in (
            (["--actions", "lock(zed)"], f"unknown action 'lock(zed)' in --actions {declared}"),
            (["--actions", "lock"], f"unknown action 'lock' in --actions {declared}"),
            (["--actions", "@a0.0"], f"unknown action '@a0.0' in --actions {declared}"),
            # A comma inside brackets does not split the entry.
            (["--actions", "lock(alice,bob)"], f"unknown action 'lock(alice,bob)' in --actions {declared}"),
            (["--actions", "lock(alice"], "invalid --actions entry 'lock(alice': unbalanced brackets"),
            (["--actions", "lock(alice]"], "invalid --actions entry 'lock(alice]': unbalanced brackets"),
            (["--actions", "lock(alice))"], "invalid --actions entry 'lock(alice))': unbalanced brackets"),
            (["--symmetry", "@0.0:@0.1"], "--symmetry: unknown state variable '@0.0'"),
            (["--symmetry", "locked[alice]:locked[zed]"], "--symmetry: unknown state variable 'locked[zed]'"),
            (["--symmetry", "locked[alice,bob]:busy"], "--symmetry: unknown state variable 'locked[alice,bob]'"),
            (["--symmetry", "locked[alice:locked[bob]"],
             "invalid --symmetry spec 'locked[alice:locked[bob]': unbalanced brackets"),
            (["--terminal", "@0.0"], "--terminal: '@0.0' is an internal name and cannot be written in an "
                                     "expression; write a map cell as `m[key]`"),
            (["--terminal", "locked[zed]"], "Key 'zed' in 'locked[zed]' is not a key of map 'locked'"),
            (["--conserve", "locked[alice] + 1"],
             "Arithmetic/ordered comparison is only supported on `int` variables, not bool 'locked[alice]'"),
        ):
            with self.subTest(args=args):
                proc = run_cli("structure", str(self.spec), "--checks", "none", *args)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn(msg, proc.stderr)

    def test_cli_expressions_name_map_cells(self) -> None:
        proc = run_cli("structure", str(self.spec), "--checks", "none", "--monotone", "locked[alice]")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("[structure] monotone: VIOLATION (monotone): locked[alice] (action unlock(alice): true -> false; "
                      "s0 = {\"busy\": false, \"locked[alice]\": true, \"locked[bob]\": false}, "
                      "s1 = {\"busy\": false, \"locked[alice]\": false, \"locked[bob]\": false})", proc.stdout)
        term = run_cli("structure", str(self.spec), "--checks", "scc", "--terminal", "locked[alice] and locked[bob]")
        self.assertEqual(term.returncode, 0, term.stdout + term.stderr)

    def test_keys_containing_next_and_signs(self) -> None:
        # Codex review (PR-B): a key spelled `next_key` is not a `next.` reference, and the `-` of
        # `c[-1]` is not an arithmetic operator; the decision comes from the tokens, not the message.
        spec = _write_file(self.tmp, "nk.xry", (
            "mode bmc\nsteps 2\nmap m : next_key | nextx | b -> bool = false\n"
            "map c : -1..0 -> 0..2 = 0\nmap n : nextq | nexty -> 0..2 = 0\nmap d : -1..0 -> bool = false\n"
            "action go(k in m): true => next.m[k]\naction up(k in c): c[k] < 2 => next.c[k] == c[k] + 1\naction upn(k in n): n[k] < 2 => next.n[k] == n[k] + 1\n"
            "forbid false\n"))
        ok = {
            ("--monotone", "m[next_key]"): "monotone: MONOTONE (latch: true -> true): m[next_key] ",
            ("--monotone", "m[nextx] or m[b]"): "monotone: MONOTONE (latch: true -> true): m[nextx] or m[b] ",
            ("--monotone", "d[-1]"): "monotone: MONOTONE (latch: true -> true): d[-1] ",
            ("--monotone", "n[nexty]"): "monotone: MONOTONE (>=): n[nexty] ",
            ("--monotone", "c[-1] + n[nexty]"): "monotone: MONOTONE (>=): c[-1] + n[nexty] ",
            ("--conserve", "c[-1] + n[nexty]"): "conserve: VIOLATION (conserve): c[-1] + n[nexty] ",
            ("--terminal", "m[next_key] and m[nextx]"): "Result: PASS",
            ("--symmetry", "m[next_key]:m[nextx]"): "symmetry: SYMMETRIC: m[next_key]:m[nextx] ",
            ("--symmetry", "m[next_key]:m[b],c[-1]:c[0],n[nextq]:n[nexty]"): "symmetry: SYMMETRIC: m[next_key]:m[b],c[-1]:c[0],n[nextq]:n[nexty] ",
        }
        for (opt, expr), want in ok.items():
            with self.subTest(opt=opt, expr=expr):
                proc = run_cli("structure", str(spec), "--checks", "none", opt, expr)
                self.assertIn(proc.returncode, (0, 1), proc.stdout + proc.stderr)
                self.assertIn(f"[structure] {want}", proc.stdout)
        bad = {
            ("--monotone", "next.m[b]"): "`next.` is only allowed in `trans`, `action` effect, or fairness (not in `--monotone`)",
            ("--monotone", "next.n[nexty] + 1"): "`next.` is only allowed in `trans`, `action` effect, or fairness (not in `--monotone`)",
            ("--terminal", "next.m[nextx]"): "`next.` is only allowed in `trans`, `action` effect, or fairness (not in `--terminal`)",
            # Both parses fail: an arithmetic operator token selects the integer parse's message.
            ("--monotone", "m[next_key] +"): "not bool 'm[next_key]'",
            ("--monotone", "d[-1] and"): "Expected expression, got end of line",
            ("--monotone", "m[b] -> "): "Expected expression, got end of line",
            ("--conserve", "m[next_key]"): "not bool 'm[next_key]'",
        }
        for (opt, expr), msg in bad.items():
            with self.subTest(opt=opt, expr=expr):
                proc = run_cli("structure", str(spec), "--checks", "none", opt, expr)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn(msg, proc.stderr)

    def test_bracket_split_is_comma_split_without_brackets(self) -> None:
        for raw in ("a", "a,b", " a , b ", "a,,b", ",", "", "a:b,c:d", "x y,z"):
            self.assertEqual(structure_audit._split_top_level(raw), raw.split(","))
        self.assertEqual(structure_audit._split_top_level("m[a,b]:m[b,a],mv(a,b)"), ["m[a,b]:m[b,a]", "mv(a,b)"])
        for raw in ("(", "]", "(]", "[)", "a(b", "a)b("):
            self.assertIsNone(structure_audit._split_top_level(raw))


if __name__ == "__main__":
    unittest.main()
