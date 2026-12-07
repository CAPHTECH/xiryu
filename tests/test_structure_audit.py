"""Comprehensive tests for `xiryu-forge/structure_audit.py` and `xiryu.py structure`."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import stat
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
    run_cli,
    speaks_protocol,
)

# Ensure xiryu-forge is on sys.path via root CLI module
_ = REPO / "xiryu.py"
import domain_tv  # noqa: E402
import runner  # noqa: E402
import structure_audit  # noqa: E402


STRUCTURE_RESULT_PREFIX = "[structure] Result: "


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
        proc = run_cli("structure", str(spec_xry), env=env)
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, STRUCTURE_RESULT_PREFIX), "REJECTED")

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
        # Python DSFL `approval_flow` must exit 2 cleanly
        proc_py = run_cli("structure", str(spec_dsl), "--domain", "approval_flow")
        self.assertEqual(proc_py.returncode, 2, proc_py.stdout + proc_py.stderr)
        self.assertIn("Python DSFL", proc_py.stderr)

        # Mocked 1-step TV failure -> fail-closed exit 2
        fake_fail = domain_tv.TVResult(domain_tv.TV_FAIL, "simulated translator bug")
        with mock.patch.object(domain_tv, "validate_translation", return_value=fake_fail):
            with self.assertRaises(runner.XiryuError):
                structure_audit.audit_structure(spec_dsl, domain="state_machine")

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
        self.assertIn("action put_a: IDEMPOTENT (stutter: a(a(s)) == a(s), DRAT-certified)", p_all.stdout)
        self.assertIn(
            "action credit_once: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)",
            p_all.stdout,
        )
        self.assertIn("action inc_bal: NON-IDEMPOTENT", p_all.stdout)
        # Commutativity: commutes vs diamond-safe vs divergent state
        self.assertIn("pair (put_a, put_b): COMMUTES (diamond + enablement, DRAT-certified)", p_all.stdout)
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


if __name__ == "__main__":
    unittest.main()
