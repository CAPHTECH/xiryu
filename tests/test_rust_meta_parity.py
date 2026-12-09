"""Differential A/B parity tests between Rust meta audit (`meta-xry` / `decl-meta`) and pure Python."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import KERNEL_BIN, REPO, cadical_path, requires_cadical, requires_kernel

import rust_bridge

XIRYU_PY = str(REPO / "xiryu.py")


def _norm_stdout(text: str) -> str:
    return re.sub(r"\d+\.\d+s", "<TIME>s", text)


def _run_xiryu(
    args: list[str],
    *,
    use_rust: bool,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if use_rust:
        env.pop("XIRYU_NO_RUST_FORGE", None)
        env["XIRYU_REQUIRE_RUST_FORGE"] = "1"
    else:
        env.pop("XIRYU_REQUIRE_RUST_FORGE", None)
        env["XIRYU_NO_RUST_FORGE"] = "1"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, XIRYU_PY, *args],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _find_forge_bin() -> str:
    bin_path = rust_bridge.resolve_forge_bin()
    if not bin_path:
        raise unittest.SkipTest("xiryu-forge binary not found")
    return bin_path


def _find_cadical_and_kernel() -> tuple[str, str]:
    cadical = cadical_path()
    if not cadical or not Path(cadical).is_file():
        raise unittest.SkipTest("cadical binary not found")
    if not KERNEL_BIN.is_file():
        raise unittest.SkipTest("xiryu-kernel binary not found")
    return cadical, str(KERNEL_BIN)


@requires_cadical
@requires_kernel
class RustMetaXryParityTest(unittest.TestCase):
    def _assert_meta_ab_parity(
        self,
        args_builder,
        *,
        expected_rc: int | None = None,
        forbid_rc2: bool = True,
        check_standalone_cli: bool = False,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            py_json = Path(tmpdir) / "py.json"
            rs_json = Path(tmpdir) / "rs.json"

            args_py = args_builder(tmpdir, str(py_json))
            args_rs = args_builder(tmpdir, str(rs_json))

            proc_py = _run_xiryu(args_py, use_rust=False)
            proc_rs = _run_xiryu(args_rs, use_rust=True)

            self.assertEqual(
                proc_py.returncode,
                proc_rs.returncode,
                f"rc mismatch:\nPY stdout:\n{proc_py.stdout}\nPY stderr:\n{proc_py.stderr}\n"
                f"RS stdout:\n{proc_rs.stdout}\nRS stderr:\n{proc_rs.stderr}",
            )
            if forbid_rc2:
                self.assertNotEqual(proc_rs.returncode, 2, proc_rs.stdout + proc_rs.stderr)
            if expected_rc is not None:
                self.assertEqual(proc_rs.returncode, expected_rc, proc_rs.stdout + proc_rs.stderr)
            self.assertEqual(_norm_stdout(proc_py.stdout), _norm_stdout(proc_rs.stdout))
            self.assertEqual(_norm_stdout(proc_py.stderr), _norm_stdout(proc_rs.stderr))
            if py_json.is_file() or rs_json.is_file():
                self.assertTrue(py_json.is_file() and rs_json.is_file())
                self.assertEqual(
                    json.loads(py_json.read_text(encoding="utf-8")),
                    json.loads(rs_json.read_text(encoding="utf-8")),
                )

            if check_standalone_cli:
                forge_bin = _find_forge_bin()
                cadical, kernel = _find_cadical_and_kernel()
                cli_json = Path(tmpdir) / "cli.json"
                raw_args = args_builder(tmpdir, str(cli_json))
                assert raw_args[0] == "meta"
                cli_proc = subprocess.run(
                    [forge_bin, "meta-xry", "--cadical", cadical, "--kernel", kernel, *raw_args[1:]],
                    cwd=str(REPO),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(cli_proc.returncode, proc_rs.returncode, cli_proc.stderr)
                builtin_sm = "<builtin:state_machine.toml>"
                resolved_sm = str(REPO / "xiryu-forge/declarative_templates/state_machine.toml")
                cli_out = cli_proc.stdout.replace(builtin_sm, resolved_sm)
                self.assertEqual(_norm_stdout(cli_out), _norm_stdout(proc_rs.stdout))
                if cli_json.is_file():
                    cli_data = json.loads(cli_json.read_text(encoding="utf-8"))
                    if cli_data.get("domain_source") == builtin_sm:
                        cli_data["domain_source"] = resolved_sm
                    self.assertEqual(
                        cli_data,
                        json.loads(rs_json.read_text(encoding="utf-8")),
                    )

    def test_xry_bmc_include_directives_reachability_and_cli(self) -> None:
        def build(tmpdir: str, json_out: str) -> list[str]:
            inc_path = Path(tmpdir) / "inc_props.xry"
            spec_path = Path(tmpdir) / "spec.xry"
            inc_path.write_text(
                "var approved\nvar paid\ninit not approved and not paid\n",
                encoding="utf-8",
            )
            spec_path.write_text(
                "include inc_props.xry\n"
                "mode bmc\n"
                "steps 2\n"
                "int x 0..3\n"
                "init x == 0\n"
                "action approve: not approved => next.approved and unchanged(paid, x)\n"
                "action step: x < 2 => next.x == x + 1 and unchanged(approved, paid)\n"
                "# meta:allow-stronger\n"
                "forbid paid and not approved\n"
                "# meta:allow-redundant\n"
                "rule x <= 3\n"
                "forbid x >= 3\n",
                encoding="utf-8",
            )
            return [
                "meta",
                "--check-properties",
                "--traceability",
                "--check-reachability",
                "--json-out",
                json_out,
                str(spec_path),
            ]

        self._assert_meta_ab_parity(build, check_standalone_cli=True)

    def test_xry_induction_and_depth(self) -> None:
        def build(tmpdir: str, json_out: str) -> list[str]:
            spec_path = Path(tmpdir) / "ind.xry"
            spec_path.write_text(
                "mode induction\n"
                "steps 1\n"
                "int c 0..3\n"
                "init c == 0\n"
                "action inc: c < 2 => next.c == c + 1\n"
                "action hold: c >= 2 and c <= 2 => unchanged(c)\n"
                "forbid c >= 3\n",
                encoding="utf-8",
            )
            return [
                "meta",
                "--depth",
                "2",
                "--check-properties",
                "--traceability",
                "--json-out",
                json_out,
                str(spec_path),
            ]

        self._assert_meta_ab_parity(build)

    def test_xry_ltl_complete_liveness_support_and_redundant_exit(self) -> None:
        def build_pass(tmpdir: str, json_out: str) -> list[str]:
            spec_path = Path(tmpdir) / "ltl_pass.xry"
            spec_path.write_text(
                "mode ltl_complete\n"
                "steps 2\n"
                "var done\n"
                "init not done\n"
                "# meta:allow-redundant\n"
                "action stay0: not done => unchanged(done)\n"
                "action go: not done => next.done\n"
                "# meta:allow-redundant\n"
                "action stay1: done => unchanged(done)\n"
                "weak_fair go\n"
                "eventually done\n",
                encoding="utf-8",
            )
            return [
                "meta",
                "--check-liveness-support",
                "--check-properties",
                "--traceability",
                "--json-out",
                json_out,
                str(spec_path),
            ]

        self._assert_meta_ab_parity(build_pass)

        def build_warn(tmpdir: str, json_out: str) -> list[str]:
            spec_path = Path(tmpdir) / "redundant_spec.xry"
            spec_path.write_text(
                "mode bmc\n"
                "steps 2\n"
                "var a\n"
                "var b\n"
                "init not a and not b\n"
                "rule not (a and b)\n"
                "trans next.a -> a\n"
                "trans next.b -> a\n"
                "forbid b\n",
                encoding="utf-8",
            )
            return ["meta", "--json-out", json_out, str(spec_path)]

        self._assert_meta_ab_parity(build_warn, expected_rc=1)

    def test_xry_nbsp_and_include_error_parity(self) -> None:
        def build_nbsp(tmpdir: str, json_out: str) -> list[str]:
            spec_path = Path(tmpdir) / "nbsp.xry"
            spec_path.write_text(
                "mode bmc\n"
                "steps 1\n"
                "var a\n"
                "init not\u00a0a\n"
                "rule not\u00a0a\n"
                "forbid a\n",
                encoding="utf-8",
            )
            return ["meta", "--json-out", json_out, str(spec_path)]

        self._assert_meta_ab_parity(build_nbsp, expected_rc=0, check_standalone_cli=True)

        def build_inc_err(tmpdir: str, _json_out: str) -> list[str]:
            inc_path = Path(tmpdir) / "inc_bad.xry"
            spec_path = Path(tmpdir) / "main_bad.xry"
            inc_path.write_text("var a\nforbid ghost_var\n", encoding="utf-8")
            spec_path.write_text("include inc_bad.xry\nmode bmc\nsteps 1\n", encoding="utf-8")
            return ["meta", str(spec_path)]

        with tempfile.TemporaryDirectory() as tmpdir:
            args = build_inc_err(tmpdir, "")
            proc_py = _run_xiryu(args, use_rust=False)
            proc_rs = _run_xiryu(args, use_rust=True)
            self.assertEqual(proc_py.returncode, 2)
            self.assertEqual(proc_rs.returncode, 2)
            self.assertEqual(proc_py.stdout, proc_rs.stdout)
            self.assertEqual(proc_py.stderr, proc_rs.stderr)
            self.assertIn("inc_bad.xry:2:", proc_rs.stderr)

            forge_bin = _find_forge_bin()
            cadical, kernel = _find_cadical_and_kernel()
            cli_proc = subprocess.run(
                [forge_bin, "meta-xry", "--cadical", cadical, "--kernel", kernel, *args[1:]],
                cwd=str(REPO),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(cli_proc.returncode, 2)
            self.assertIn("inc_bad.xry:2:", cli_proc.stderr)

    def test_xry_parallel_worker_error_min_index_deterministic(self) -> None:
        real_cadical, _ = _find_cadical_and_kernel()
        spec_txt = (
            "mode bmc\n"
            "steps 0\n"
            "var a\n"
            "var b\n"
            "init not a\n"
            "init not b\n"
            "rule not a\n"
            "rule not b\n"
            "forbid a or b\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            spec = td / "m1.xry"
            spec.write_text(spec_txt, encoding="utf-8")
            wrapper = td / "cad_delay_first.py"
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys, time\n"
                "cnf = sys.argv[-2]\n"
                "lines = [l.strip() for l in open(cnf) if l.strip() and not l.startswith('p cnf')]\n"
                "# Mutant 0 deletes `rule not a` -> one '-1 0' clause, two '-2 0' clauses\n"
                "if lines.count('-1 0') == 1 and lines.count('-2 0') == 2:\n"
                "    time.sleep(0.25)\n"
                "    sys.stderr.write('ERR_FIRST_MUTANT\\n')\n"
                "    sys.exit(1)\n"
                "# Mutant 1 deletes `rule not b` -> two '-1 0' clauses, one '-2 0' clause\n"
                "if lines.count('-1 0') == 2 and lines.count('-2 0') == 1:\n"
                "    sys.stderr.write('ERR_LATER_MUTANT\\n')\n"
                "    sys.exit(1)\n"
                f"r = subprocess.run([{real_cadical!r}] + sys.argv[1:], capture_output=True, text=True)\n"
                "sys.stdout.write(r.stdout); sys.stderr.write(r.stderr); sys.exit(r.returncode)\n",
                encoding="utf-8",
            )
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
            env = {"XIRYU_CADICAL": str(wrapper)}
            proc_py = _run_xiryu(["meta", str(spec)], use_rust=False, extra_env=env)
            self.assertEqual(proc_py.returncode, 2, proc_py.stderr)
            self.assertIn("ERR_FIRST_MUTANT", proc_py.stderr)
            self.assertNotIn("ERR_LATER_MUTANT", proc_py.stderr)

            for _ in range(3):
                proc_rs = _run_xiryu(["meta", str(spec)], use_rust=True, extra_env=env)
                self.assertEqual(proc_rs.returncode, 2, proc_rs.stderr)
                self.assertIn("ERR_FIRST_MUTANT", proc_rs.stderr)
                self.assertNotIn("ERR_LATER_MUTANT", proc_rs.stderr)


@requires_cadical
@requires_kernel
class RustDeclMetaParityTest(unittest.TestCase):
    def _assert_decl_ab_parity(
        self,
        args_builder,
        *,
        expected_rc: int | None = None,
        forbid_rc2: bool = True,
        check_standalone_cli: bool = False,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            py_json = Path(tmpdir) / "py.json"
            rs_json = Path(tmpdir) / "rs.json"

            args_py = args_builder(tmpdir, str(py_json))
            args_rs = args_builder(tmpdir, str(rs_json))

            proc_py = _run_xiryu(args_py, use_rust=False)
            proc_rs = _run_xiryu(args_rs, use_rust=True)

            self.assertEqual(
                proc_py.returncode,
                proc_rs.returncode,
                f"rc mismatch:\nPY stdout:\n{proc_py.stdout}\nPY stderr:\n{proc_py.stderr}\n"
                f"RS stdout:\n{proc_rs.stdout}\nRS stderr:\n{proc_rs.stderr}",
            )
            if forbid_rc2:
                self.assertNotEqual(proc_rs.returncode, 2, proc_rs.stdout + proc_rs.stderr)
            if expected_rc is not None:
                self.assertEqual(proc_rs.returncode, expected_rc, proc_rs.stdout + proc_rs.stderr)
            self.assertEqual(_norm_stdout(proc_py.stdout), _norm_stdout(proc_rs.stdout))
            self.assertEqual(_norm_stdout(proc_py.stderr), _norm_stdout(proc_rs.stderr))
            if py_json.is_file() or rs_json.is_file():
                self.assertTrue(py_json.is_file() and rs_json.is_file())
                self.assertEqual(
                    json.loads(py_json.read_text(encoding="utf-8")),
                    json.loads(rs_json.read_text(encoding="utf-8")),
                )

            if check_standalone_cli:
                forge_bin = _find_forge_bin()
                cadical, kernel = _find_cadical_and_kernel()
                cli_json = Path(tmpdir) / "cli.json"
                raw_args = args_builder(tmpdir, str(cli_json))
                assert raw_args[0] == "meta"
                cli_proc = subprocess.run(
                    [forge_bin, "decl-meta", "--cadical", cadical, "--kernel", kernel, *raw_args[1:]],
                    cwd=str(REPO),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(cli_proc.returncode, proc_rs.returncode, cli_proc.stderr)
                builtin_sm = "<builtin:state_machine.toml>"
                resolved_sm = str(REPO / "xiryu-forge/declarative_templates/state_machine.toml")
                cli_out = cli_proc.stdout.replace(builtin_sm, resolved_sm)
                self.assertEqual(_norm_stdout(cli_out), _norm_stdout(proc_rs.stdout))
                if cli_json.is_file():
                    cli_data = json.loads(cli_json.read_text(encoding="utf-8"))
                    if cli_data.get("domain_source") == builtin_sm:
                        cli_data["domain_source"] = resolved_sm
                    self.assertEqual(
                        cli_data,
                        json.loads(rs_json.read_text(encoding="utf-8")),
                    )

    def test_state_machine_safety_and_cli(self) -> None:
        def build(tmpdir: str, json_out: str) -> list[str]:
            spec = Path(tmpdir) / "sm.dsl"
            spec.write_text(
                "mode bmc\n"
                "steps 3\n"
                "states idle, active, done\n"
                "initial idle\n"
                "flags ok, finished\n"
                "transition start: idle -> active set ok\n"
                "transition skip: idle -> active\n"
                "transition finish: active -> done when ok set finished\n"
                "# meta:allow-redundant\n"
                "transition stay: done -> done\n"
                "invariant (state != done) or finished\n"
                "never (state == done) and not ok\n",
                encoding="utf-8",
            )
            return [
                "meta",
                "--domain",
                "state_machine",
                "--jobs",
                "2",
                "--check-properties",
                "--traceability",
                "--json-out",
                json_out,
                str(spec),
            ]

        self._assert_decl_ab_parity(build, expected_rc=0, check_standalone_cli=True)

    def test_state_machine_ltl_liveness_support(self) -> None:
        def build(tmpdir: str, json_out: str) -> list[str]:
            spec = Path(tmpdir) / "ltl.dsl"
            spec.write_text(
                "mode ltl_complete\n"
                "steps 3\n"
                "states s0, s1\n"
                "initial s0\n"
                "# meta:allow-redundant\n"
                "transition stay0: s0 -> s0\n"
                "transition go: s0 -> s1\n"
                "# meta:allow-redundant\n"
                "transition stay: s1 -> s1\n"
                "weak_fair go\n"
                "eventually state == s1\n",
                encoding="utf-8",
            )
            return [
                "meta",
                "--domain",
                "state_machine",
                "--check-liveness-support",
                "--check-properties",
                "--traceability",
                "--json-out",
                json_out,
                str(spec),
            ]

        self._assert_decl_ab_parity(build, expected_rc=0)

    def test_workflow_auto_steps_and_strict(self) -> None:
        def build(tmpdir: str, json_out: str) -> list[str]:
            spec = Path(tmpdir) / "wf.dsl"
            spec.write_text(
                "mode induction\n"
                "horizon 1\n"
                "states draft, reviewed, paid\n"
                "initial draft\n"
                "roles author, reviewer\n"
                "user alice: author\n"
                "user bob: reviewer\n"
                "records auth_by, rev_by\n"
                "flags ok\n"
                "transition review: draft -> reviewed by reviewer record rev_by set ok\n"
                "transition pay: reviewed -> paid by author when ok and actor != rev_by record auth_by\n"
                "forbid_state paid when not ok\n"
                "forbid_flag ok when state == draft\n"
                "require_before paid ok\n"
                "separate auth_by rev_by\n",
                encoding="utf-8",
            )
            return [
                "meta",
                "--domain",
                "workflow",
                "--auto-steps",
                "4",
                "--jobs",
                "2",
                "--strict",
                "--json-out",
                json_out,
                str(spec),
            ]

        self._assert_decl_ab_parity(build)

    def test_cluster_allow_redundant_all(self) -> None:
        def build(tmpdir: str, json_out: str) -> list[str]:
            spec = Path(tmpdir) / "cluster.dsl"
            spec.write_text(
                "mode induction\n"
                "steps 1\n"
                "pool nodes 3 {\n"
                "  healthy: bool = true\n"
                "  leader: bool = false\n"
                "}\n"
                "# meta:allow-redundant:all\n"
                "action drain(n in nodes): n.healthy and not n.leader and count(m in nodes: m.healthy) > 2 => not next(n.healthy)\n"
                "action recover(n in nodes): not n.healthy => next(n.healthy)\n"
                "action elect(n in nodes): n.healthy and count(m in nodes: m.leader) == 0 => next(n.leader)\n"
                "action step_down(n in nodes): n.leader => not next(n.leader)\n"
                "assume forall(n in nodes: n.leader -> n.healthy)\n"
                "quorum_ready nodes\n"
                "no_total_outage nodes\n"
                "single_leader nodes\n",
                encoding="utf-8",
            )
            return [
                "meta",
                "--domain",
                "cluster",
                "--jobs",
                "2",
                "--json-out",
                json_out,
                str(spec),
            ]

        self._assert_decl_ab_parity(build)

    def test_config_policy_tv_and_no_reachability(self) -> None:
        def build(tmpdir: str, json_out: str) -> list[str]:
            spec = Path(tmpdir) / "cfg.dsl"
            spec.write_text(
                "mode induction\n"
                "steps 1\n"
                "var prod_locked\n"
                "int cfg_web_replicas 0..4\n"
                "pool pods 3 {\n"
                "  healthy: bool = true\n"
                "}\n"
                "assume cfg_web_replicas == 3\n"
                "init not prod_locked\n"
                "action drain_pod(p in pods): p.healthy and count(m in pods: m.healthy) > 2 => not next(p.healthy)\n"
                "action start_pod(p in pods): not p.healthy => next(p.healthy)\n"
                "require_healthy count(p in pods: p.healthy) >= 2\n"
                "no_single_point_of_failure cfg_web_replicas\n",
                encoding="utf-8",
            )
            return [
                "meta",
                "--domain",
                "config_policy",
                "--verify-mutants-tv",
                "--no-reachability",
                "--json-out",
                json_out,
                str(spec),
            ]

        self._assert_decl_ab_parity(build)

    def test_existing_peterson_examples(self) -> None:
        peterson_rel = "examples/declarative/peterson_dsl.toml"
        peterson_schema = REPO / peterson_rel
        peterson_safety = REPO / "examples/declarative/peterson_safety.dsl"
        peterson_liveness = REPO / "examples/declarative/peterson_liveness.dsl"
        if not peterson_schema.is_file() or not peterson_liveness.is_file():
            self.skipTest("peterson declarative example missing")

        # Relative --domain path + Liveness with default steps -> INCONCLUSIVE (exit 3) parity
        def build_inc(_tmpdir: str, json_out: str) -> list[str]:
            return [
                "meta",
                "--domain",
                peterson_rel,
                "--json-out",
                json_out,
                str(peterson_liveness),
            ]

        self._assert_decl_ab_parity(build_inc, expected_rc=3)

        if peterson_safety.is_file():
            def build_safe(_tmpdir: str, json_out: str) -> list[str]:
                return [
                    "meta",
                    "--domain",
                    peterson_rel,
                    "--jobs",
                    "2",
                    "--check-properties",
                    "--traceability",
                    "--json-out",
                    json_out,
                    str(peterson_safety),
                ]

            self._assert_decl_ab_parity(build_safe)

    def test_protocol_idempotent_saga_safe_parity(self) -> None:
        saga_spec = REPO / "examples/api/idempotent_saga_safe.dsl"
        if not saga_spec.is_file():
            self.skipTest("idempotent_saga_safe.dsl missing")

        def build(_tmpdir: str, json_out: str) -> list[str]:
            return [
                "meta",
                "--domain",
                "protocol",
                "--check-properties",
                "--traceability",
                "--json-out",
                json_out,
                str(saga_spec),
            ]

        self._assert_decl_ab_parity(build, expected_rc=1)

    def test_decl_parallel_worker_error_min_index_deterministic(self) -> None:
        real_cadical, _ = _find_cadical_and_kernel()
        spec_txt = (
            "mode bmc\n"
            "steps 1\n"
            "states s0, s1\n"
            "initial s0\n"
            "flags fa, fb\n"
            "assume not fa\n"
            "assume not fb\n"
            "transition stay: s0 -> s0\n"
            "forbid state == s1\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            spec = td / "m1_decl.dsl"
            spec.write_text(spec_txt, encoding="utf-8")
            wrapper = td / "cad_decl_delay_first.py"
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys, time\n"
                "cnf = sys.argv[-2]\n"
                "lines = [l.strip() for l in open(cnf) if l.strip() and not l.startswith('p cnf')]\n"
                "# First mutant deletes `assume not fa` -> '-3 0' appears once, '-4 0' twice\n"
                "if lines.count('-3 0') == 1 and lines.count('-4 0') == 2:\n"
                "    time.sleep(0.25)\n"
                "    sys.stderr.write('ERR_FIRST_MUTANT\\n')\n"
                "    sys.exit(1)\n"
                "# Second mutant deletes `assume not fb` -> '-4 0' appears once, '-3 0' twice\n"
                "if lines.count('-4 0') == 1 and lines.count('-3 0') == 2:\n"
                "    sys.stderr.write('ERR_LATER_MUTANT\\n')\n"
                "    sys.exit(1)\n"
                f"r = subprocess.run([{real_cadical!r}] + sys.argv[1:], capture_output=True, text=True)\n"
                "sys.stdout.write(r.stdout); sys.stderr.write(r.stderr); sys.exit(r.returncode)\n",
                encoding="utf-8",
            )
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
            env = {"XIRYU_CADICAL": str(wrapper)}
            args = ["meta", "--domain", "state_machine", "--jobs", "2", str(spec)]

            proc_py = _run_xiryu(args, use_rust=False, extra_env=env)
            self.assertEqual(proc_py.returncode, 2, proc_py.stderr)
            self.assertIn("ERR_FIRST_MUTANT", proc_py.stderr)
            self.assertNotIn("ERR_LATER_MUTANT", proc_py.stderr)

            for _ in range(3):
                proc_rs = _run_xiryu(args, use_rust=True, extra_env=env)
                self.assertEqual(proc_rs.returncode, 2, proc_rs.stderr)
                self.assertIn("ERR_FIRST_MUTANT", proc_rs.stderr)
                self.assertNotIn("ERR_LATER_MUTANT", proc_rs.stderr)


if __name__ == "__main__":
    unittest.main()
