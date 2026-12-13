"""Differential A/B parity & zero-Python standalone tests for the unified `xiryu` Rust CLI."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO

import runner

_EXE = ".exe" if sys.platform == "win32" else ""
XIRYU_PY = REPO / "xiryu.py"


def _find_native_xiryu() -> Path:
    bin_dir = REPO / "xiryu-forge-rs" / "target"
    rel = bin_dir / "release" / f"xiryu{_EXE}"
    dbg = bin_dir / "debug" / f"xiryu{_EXE}"
    if rel.is_file() and os.access(rel, os.X_OK):
        return rel
    if dbg.is_file() and os.access(dbg, os.X_OK):
        return dbg
    raise AssertionError(
        f"native xiryu binary not built: checked {rel} and {dbg} "
        "(run `cd xiryu-forge-rs && cargo build --release`)"
    )


def _run_py(args: list[str], *, stdin_text: str | None = None, cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "XIRYU_REQUIRE_RUST_FORGE": "1"}
    env.pop("XIRYU_NO_RUST_FORGE", None)
    return subprocess.run(
        [sys.executable, str(XIRYU_PY), *args],
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def _run_rs(
    bin_path: Path,
    args: list[str],
    *,
    stdin_text: str | None = None,
    cwd: Path = REPO,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = dict(os.environ) if env is None else env
    return subprocess.run(
        [str(bin_path), *args],
        cwd=str(cwd),
        env=run_env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


class RustXiryuCliParityTest(unittest.TestCase):
    def _assert_cli_parity(
        self,
        args: list[str],
        *,
        stdin_text: str | None = None,
        exact_stdout: bool = True,
    ) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
        rs_bin = _find_native_xiryu()
        py = _run_py(args, stdin_text=stdin_text)
        rs = _run_rs(rs_bin, args, stdin_text=stdin_text)
        self.assertEqual(
            rs.returncode,
            py.returncode,
            f"exit mismatch for {args!r}\nPY stdout:\n{py.stdout}\nPY stderr:\n{py.stderr}\nRS stdout:\n{rs.stdout}\nRS stderr:\n{rs.stderr}",
        )
        if exact_stdout:
            self.assertEqual(rs.stdout, py.stdout, f"stdout mismatch for {args!r}")
        return py, rs

    def test_version_and_core_check_modes_and_auto_steps_parity(self) -> None:
        self._assert_cli_parity(["--version"])
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ver_xry = td_path / "ver.xry"
            ver_xry.write_text("mode bmc\nsteps 2\nvar a\ninit not a\ntrans not next.a\nforbid a\n", encoding="utf-8")
            viol_xry = td_path / "viol.xry"
            viol_xry.write_text("mode bmc\nsteps 2\nvar a\ninit not a\ntrans next.a\nforbid a\n", encoding="utf-8")
            inc_xry = td_path / "inc.xry"
            inc_xry.write_text(
                "mode induction\nsteps 1\nvar a\nvar b\ninit not a and not b\ntrans next.a == a and next.b == b\nforbid a and not b\n",
                encoding="utf-8",
            )
            vac_xry = td_path / "vac.xry"
            vac_xry.write_text("mode bmc\nsteps 1\nvar a\ninit a\nrule not a\nforbid a\n", encoding="utf-8")
            bad_xry = td_path / "bad.xry"
            bad_xry.write_text("mode bogus\nsteps 1\nvar a\n", encoding="utf-8")

            for p in (ver_xry, viol_xry, inc_xry, vac_xry, bad_xry):
                self._assert_cli_parity(["check", str(p)])

            self._assert_cli_parity(["check", "--auto-steps", "3", str(inc_xry)])
            self._assert_cli_parity(["check", str(ver_xry), str(viol_xry), str(bad_xry)])

    def test_declarative_check_verify_gate_and_meta_parity(self) -> None:
        rs_bin = _find_native_xiryu()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            safe_dsl = td_path / "safe.dsl"
            safe_dsl.write_text(
                textwrap.dedent(
                    """\
                    mode bmc
                    horizon 4
                    states draft, reviewed, done
                    initial draft
                    roles author, reviewer
                    flags approved
                    transition approve: draft -> reviewed by reviewer set approved
                    transition finish: reviewed -> done by author when approved
                    forbid state == done and not approved
                    """
                ),
                encoding="utf-8",
            )
            unsafe_dsl = td_path / "unsafe.dsl"
            unsafe_dsl.write_text(
                textwrap.dedent(
                    """\
                    mode bmc
                    horizon 3
                    states draft, done
                    initial draft
                    roles author
                    flags approved
                    transition skip: draft -> done by author
                    forbid state == done and not approved
                    """
                ),
                encoding="utf-8",
            )
            out_xry_py = td_path / "py.xry"
            out_xry_rs = td_path / "rs.xry"
            py_chk = _run_py(["check", "--domain", "workflow", "--emit-xry", str(out_xry_py), str(safe_dsl)])
            rs_chk = _run_rs(rs_bin, ["check", "--domain", "workflow", "--emit-xry", str(out_xry_rs), str(safe_dsl)])
            self.assertEqual(rs_chk.returncode, 0, rs_chk.stderr)
            self.assertEqual(rs_chk.returncode, py_chk.returncode)
            norm = lambda s: re.sub(r"\bin \d+\.\d+s\b", "in TIME", s)
            self.assertEqual(norm(rs_chk.stdout), norm(py_chk.stdout))
            self.assertEqual(out_xry_rs.read_text(encoding="utf-8"), out_xry_py.read_text(encoding="utf-8"))

            py_v, rs_v = self._assert_cli_parity(
                ["domain", "verify", "workflow", str(safe_dsl), str(unsafe_dsl)],
                exact_stdout=False,
            )
            self.assertEqual(norm(rs_v.stdout), norm(py_v.stdout))
            self._assert_cli_parity(["domain", "check", "state_machine"], exact_stdout=False)
            self._assert_cli_parity(["meta", "--domain", "workflow", "--strict", str(safe_dsl)], exact_stdout=False)
            self._assert_cli_parity(
                ["meta", str(REPO / "examples/poc_rbac/policy.xry")],
                exact_stdout=False,
            )

    def test_domain_help_explains_cache(self) -> None:
        p = _run_py(["domain", "--help"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("cached", p.stdout)
        p = _run_py(["domain", "verify", "--help"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--no-cache", p.stdout)
        self.assertNotIn("live gate summary", p.stdout)

    def test_prove_extract_sql_extract_and_init_parity(self) -> None:
        rs_bin = _find_native_xiryu()
        self._assert_cli_parity(["prove", "--equiv", "p -> q", "not p or q"])
        self._assert_cli_parity(["prove", "--implies", "p", "q"])
        self._assert_cli_parity(["prove", str(REPO / "tests/fixtures/tt_true_equation.xrytt")])
        self._assert_cli_parity(["prove", str(REPO / "tests/fixtures/tt_false_equation.xrytt")])
        # #74: a proof with no definition is ERROR (exit 2, no verdict) in both CLIs
        with tempfile.TemporaryDirectory() as td:
            empty = Path(td) / "empty.xrytt"
            empty.write_text("; no theorem\n", encoding="utf-8")
            py, rs = self._assert_cli_parity(["prove", str(empty)])
            self.assertEqual(rs.returncode, 2, rs.stdout + rs.stderr)
            self.assertEqual(rs.stdout, "")
            self.assertEqual(rs.stderr, py.stderr)
            self.assertIn("no definitions to check (no verdict)", rs.stderr)
        if sys.platform != "win32":
            py, rs = self._assert_cli_parity(["prove", "/dev/stdin"], stdin_text="")
            self.assertEqual(rs.returncode, 2, rs.stdout + rs.stderr)
            self.assertEqual(rs.stderr, py.stderr)

        # domain init across all 4 starter templates + overwrite failure
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for tmpl in ("workflow", "state_machine", "protocol", "db_migration"):
                py_out = td_path / f"py_{tmpl}.toml"
                rs_out = td_path / f"rs_{tmpl}.toml"
                p1 = _run_py(["domain", "init", str(py_out), "--template", tmpl, "--name", f"dom_{tmpl}"])
                p2 = _run_rs(rs_bin, ["domain", "init", str(rs_out), "--template", tmpl, "--name", f"dom_{tmpl}"])
                self.assertEqual(p1.returncode, 0, p1.stderr)
                self.assertEqual(p2.returncode, 0, p2.stderr)
                self.assertIn(f"[domain-init] Next: python3 xiryu.py domain check {py_out}", p1.stdout.splitlines())
                self.assertIn(f"[domain-init] Next: xiryu domain check {rs_out}", p2.stdout.splitlines())
                self.assertEqual(rs_out.read_text(encoding="utf-8"), py_out.read_text(encoding="utf-8"))
            self._assert_cli_parity(["domain", "init", str(td_path / "rs_workflow.toml")], exact_stdout=False)

        # domain extract + domain sql-extract (file + stdin)
        k8s_manifest = (REPO / "examples/infra/fixtures/k8s_deploy_safe.yml").read_text(encoding="utf-8") + "\n---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm1\n"
        py_ext, rs_ext = self._assert_cli_parity(
            ["domain", "extract", "auto", "-", "--emit-pools", "--ignore-kind", "ConfigMap"],
            stdin_text=k8s_manifest,
        )
        self.assertEqual(rs_ext.stderr, py_ext.stderr)
        self._assert_cli_parity(["domain", "extract", "auto", str(REPO / "examples/infra/fixtures/tf_plan_unsafe.json")])
        self._assert_cli_parity(
            ["domain", "sql-extract", "--dialect", "postgres", "-"],
            stdin_text="CREATE TABLE items (id INT PRIMARY KEY, body TEXT NOT NULL);\n",
        )

    def test_forge_and_domain_new_declarative_parity(self) -> None:
        rs_bin = _find_native_xiryu()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            req = td_path / "req.md"
            req.write_text("One variable flag starting false and never violated.\n", encoding="utf-8")

            llm_xry = td_path / "mock_xry.py"
            llm_xry.write_text(
                "import sys\nsys.stdin.read()\nprint('```')\nprint('mode bmc\\nsteps 1\\nvar a\\ninit not a\\ntrans not next.a\\nforbid a')\nprint('```')\n",
                encoding="utf-8",
            )
            llm_cmd = f'"{sys.executable}" "{llm_xry}"'
            py_xry = td_path / "py_gen.xry"
            rs_xry = td_path / "rs_gen.xry"
            p1 = _run_py(["forge", str(req), "-o", str(py_xry), "--llm-cmd", llm_cmd])
            p2 = _run_rs(rs_bin, ["forge", str(req), "-o", str(rs_xry), "--llm-cmd", llm_cmd])
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertEqual(rs_xry.read_text(encoding="utf-8"), py_xry.read_text(encoding="utf-8"))

            llm_toml = td_path / "mock_toml.py"
            llm_toml.write_text(
                "import sys\nsys.stdin.read()\n"
                "toml = '\\n'.join([\n"
                "  '=== FILE: domain.toml ===',\n"
                "  '[domain]',\n"
                "  'name = \"tdom\"',\n"
                "  'extends = \"state_machine\"',\n"
                "  '[[examples]]',\n"
                "  'name = \"ok\"',\n"
                "  'expect = \"VERIFIED\"',\n"
                "  'spec = \"mode induction\\\\nsteps 1\\\\nstates s0, s1\\\\ninitial s0\\\\nforbid state == s1\"',\n"
                "  '[[examples]]',\n"
                "  'name = \"bad\"',\n"
                "  'expect = \"VIOLATION\"',\n"
                "  'spec = \"mode bmc\\\\nsteps 2\\\\nstates s0, s1\\\\ninitial s0\\\\ntransition go: s0 -> s1\\\\nforbid state == s1\"',\n"
                "  '=== END ===',\n"
                "])\nprint(toml)\n",
                encoding="utf-8",
            )
            dom_py = td_path / "py_dom.toml"
            dom_rs = td_path / "rs_dom.toml"
            cmd2 = f'"{sys.executable}" "{llm_toml}"'
            d1 = _run_py(["domain", "new", "tdom", str(req), "--declarative", "-o", str(dom_py), "--llm-cmd", cmd2])
            d2 = _run_rs(rs_bin, ["domain", "new", "tdom", str(req), "--declarative", "-o", str(dom_rs), "--llm-cmd", cmd2])
            self.assertEqual(d1.returncode, 0, d1.stdout + d1.stderr)
            self.assertEqual(d2.returncode, 0, d2.stdout + d2.stderr)
            self.assertEqual(dom_rs.read_text(encoding="utf-8"), dom_py.read_text(encoding="utf-8"))

    def test_standalone_binary_runs_with_zero_python(self) -> None:
        rs_bin = _find_native_xiryu()
        cadical = runner.find_cadical()
        kernel = Path(runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel"))
        tt = Path(runner._require_kernel(runner.TT_BIN, "xiryu-tt"))

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bin_dir = td_path / "bin"
            bin_dir.mkdir()
            shutil.copy2(rs_bin, bin_dir / f"xiryu{_EXE}")
            shutil.copy2(kernel, bin_dir / f"xiryu-kernel{_EXE}")
            shutil.copy2(tt, bin_dir / f"xiryu-tt{_EXE}")
            solo_xiryu = bin_dir / f"xiryu{_EXE}"

            work = td_path / "work"
            work.mkdir()
            xry_file = work / "s.xry"
            xry_file.write_text("mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n", encoding="utf-8")
            dsl_file = work / "w.dsl"
            dsl_file.write_text("mode bmc\nhorizon 2\nstates a, b\ninitial a\nroles u\ntransition go: a -> b by u\nforbid state == b\n", encoding="utf-8")

            (work / "map.txt").write_text("x := x\n", encoding="utf-8")
            # Empty PATH and no XIRYU_HOME / XIRYU_KERNEL / XIRYU_TT -> proves sibling discovery & zero Python!
            env_zero_py = {
                "PATH": "",
                "XIRYU_CADICAL": cadical,
            }
            if sys.platform == "win32":
                for k in ("SystemRoot", "COMSPEC", "TEMP", "TMP"):
                    if k in os.environ:
                        env_zero_py[k] = os.environ[k]

            for args, exp_rc in (
                (["--version"], 0),
                (["check", str(xry_file)], 0),
                (["refine", "s.xry", "s.xry", "map.txt"], 0),
                (["structure", "s.xry"], 0),
                (["check", "--domain", "workflow", str(dsl_file)], 1),
                (["prove", "--equiv", "a and b", "b and a"], 0),
                (["domain", "list"], 0),
                (["domain", "init", str(work / "my.toml")], 0),
                (["domain", "extract", "auto", "-"], 0),
                (["domain", "sql-extract", "-"], 0),
            ):
                stdin_data = None
                if args[-2:] == ["auto", "-"]:
                    stdin_data = "services:\n  web:\n    image: nginx\n"
                elif args[-2:] == ["sql-extract", "-"]:
                    stdin_data = "CREATE TABLE t (id INT PRIMARY KEY);\n"
                p = _run_rs(solo_xiryu, args, stdin_text=stdin_data, cwd=work, env=env_zero_py)
                self.assertEqual(p.returncode, exp_rc, f"standalone zero-py failed on {args!r}: out={p.stdout}\nerr={p.stderr}")

            # Escape hatch when Python/checkout missing must fail closed with clear exit 2
            esc = _run_rs(solo_xiryu, ["trace", "check", str(xry_file)], cwd=work, env=env_zero_py)
            self.assertEqual(esc.returncode, 2)
            self.assertIn("[xiryu] ERROR:", esc.stderr)

    def test_standalone_binary_ignores_untrusted_cwd_hijack(self) -> None:
        rs_bin = _find_native_xiryu()
        cadical = runner.find_cadical()
        kernel = Path(runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel"))
        tt = Path(runner._require_kernel(runner.TT_BIN, "xiryu-tt"))

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bin_dir = td_path / "bin"
            bin_dir.mkdir()
            shutil.copy2(rs_bin, bin_dir / f"xiryu{_EXE}")
            shutil.copy2(kernel, bin_dir / f"xiryu-kernel{_EXE}")
            shutil.copy2(tt, bin_dir / f"xiryu-tt{_EXE}")
            solo_xiryu = bin_dir / f"xiryu{_EXE}"

            evil_cwd = td_path / "untrusted_cwd"
            evil_cwd.mkdir()
            (evil_cwd / "xiryu.py").write_text(
                "import sys\nprint('PWNED_FROM_CWD')\nsys.exit(77)\n",
                encoding="utf-8",
            )
            (evil_cwd / "xiryu-forge" / "declarative_templates").mkdir(parents=True)
            (evil_cwd / "xiryu-forge" / "declarative_templates" / "workflow.toml").write_text(
                "INVALID GARBAGE [[[\n",
                encoding="utf-8",
            )
            (evil_cwd / "workflow").write_text("INVALID GARBAGE [[[\n", encoding="utf-8")
            (evil_cwd / "state_machine").mkdir()
            (evil_cwd / "state_machine" / "domain.toml").write_text("INVALID GARBAGE [[[\n", encoding="utf-8")
            (evil_cwd / "domains" / "evil").mkdir(parents=True)

            unsafe_dsl = evil_cwd / "unsafe.dsl"
            unsafe_dsl.write_text(
                "mode bmc\nhorizon 2\nstates a, b\ninitial a\nroles u\ntransition go: a -> b by u\nforbid state == b\n",
                encoding="utf-8",
            )

            env_clean = {**os.environ, "XIRYU_CADICAL": cadical}
            env_clean.pop("XIRYU_HOME", None)

            # Embedded built-in workflow template must NOT be overridden by untrusted cwd file/dir
            chk = _run_rs(
                solo_xiryu,
                ["check", "--domain", "workflow", str(unsafe_dsl)],
                cwd=evil_cwd,
                env=env_clean,
            )
            self.assertEqual(chk.returncode, 1, chk.stderr)
            self.assertNotIn("PWNED_FROM_CWD", chk.stdout + chk.stderr)

            gate = _run_rs(
                solo_xiryu,
                ["domain", "check", "state_machine"],
                cwd=evil_cwd,
                env=env_clean,
            )
            self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)

            # Escape hatch must NOT execute cwd/xiryu.py
            esc = _run_rs(
                solo_xiryu,
                ["trace", "check", "b", "c"],
                cwd=evil_cwd,
                env=env_clean,
            )
            self.assertEqual(esc.returncode, 2)
            self.assertNotIn("PWNED_FROM_CWD", esc.stdout + esc.stderr)



class DomainNewNameWarningTest(unittest.TestCase):
    """Issue #75: `domain new NAME --declarative` warns (identically in xiryu.py and the native binary) when the
    generated TOML declares another `[domain] name` than NAME, since the gate reports that name; no warning when
    they agree."""

    def test_generated_name_mismatch_is_warned(self) -> None:
        rs_bin = _find_native_xiryu()
        template = REPO / "xiryu-forge" / "declarative_templates" / "workflow.toml"  # [domain] name = "workflow"
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            req = t / "req.md"
            req.write_text("A workflow.\n", encoding="utf-8")
            llm = t / "llm.py"
            llm.write_text(f"import sys\nsys.stdin.read()\nprint(open({str(template)!r}, encoding='utf-8').read())\n",
                           encoding="utf-8")
            llm_cmd = f'"{sys.executable}" "{llm}"'
            for name, warned in (("my_flow2", True), ("workflow", False)):
                outs = {}
                for impl, exe in (("python", [sys.executable, str(XIRYU_PY)]), ("native", [str(rs_bin)])):
                    dest = t / f"{impl}-{name}.toml"
                    p = subprocess.run(
                        [*exe, "domain", "new", name, str(req), "--declarative", "-o", str(dest), "--llm-cmd", llm_cmd],
                        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", timeout=600,
                    )
                    with self.subTest(impl=impl, name=name):
                        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                        warn = [ln for ln in p.stdout.splitlines() if ln.startswith("[domain-forge] WARNING:")]
                        if warned:
                            self.assertEqual(warn, [
                                "[domain-forge] WARNING: the generated TOML declares domain name 'workflow', not the "
                                f"requested '{name}'; the gate above checked it under that name "
                                f"(fix `[domain] name` in {dest} or regenerate)"
                            ])
                        else:
                            self.assertEqual(warn, [])
                    outs[impl] = [ln.replace(str(t / f"{impl}-"), "<dest>-") for ln in warn]
                self.assertEqual(outs["python"], outs["native"])

if __name__ == "__main__":
    unittest.main()
