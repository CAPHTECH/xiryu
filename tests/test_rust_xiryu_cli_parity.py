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


def _run_raw(cmd: list[str], *, stdin_text: str | None, cwd: Path, env: dict[str, str], timeout: int,
             preexec_fn=None) -> subprocess.CompletedProcess[str]:
    """Run `cmd` and decode its output as UTF-8 without translating newlines, so that a parity
    comparison sees every byte (`text=True` would read `\r\n` as `\n`). On Windows, Python's text
    stdout writes `\r\n` where the native binary writes `\n` (a platform convention, not a message
    difference), so there the output is read as `text=True` reads it."""
    p = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=None if stdin_text is None else stdin_text.encode("utf-8"),
        capture_output=True,
        timeout=timeout,
        preexec_fn=preexec_fn,
    )
    out, err = p.stdout.decode("utf-8"), p.stderr.decode("utf-8")
    if os.name == "nt":
        out, err = (x.replace("\r\n", "\n").replace("\r", "\n") for x in (out, err))
    return subprocess.CompletedProcess(p.args, p.returncode, out, err)


def _run_py(args: list[str], *, stdin_text: str | None = None, cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "XIRYU_REQUIRE_RUST_FORGE": "1"}
    env.pop("XIRYU_NO_RUST_FORGE", None)
    return _run_raw([sys.executable, str(XIRYU_PY), *args], stdin_text=stdin_text, cwd=cwd, env=env, timeout=60)


def _run_rs(
    bin_path: Path,
    args: list[str],
    *,
    stdin_text: str | None = None,
    cwd: Path = REPO,
    env: dict[str, str] | None = None,
    preexec_fn=None,
) -> subprocess.CompletedProcess[str]:
    run_env = dict(os.environ) if env is None else env
    return _run_raw([str(bin_path), *args], stdin_text=stdin_text, cwd=cwd, env=run_env, timeout=60,
                    preexec_fn=preexec_fn)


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



def _map_bmc(body: str, steps: int = 2) -> str:
    return f"mode bmc\nsteps {steps}\n{body}"


# Issue #119 (finite maps / sets): specs with every verdict, and every SPEC ERROR class of
# tests/test_xry_maps.py (declarations, key ranges at the i64 / width boundaries, reads, indexed
# actions, fairness, the size estimate). Python (`bmc_compiler.py`) is the specification.
_MAP_VERDICT_SPECS = {
    "verified": (
        "mode bmc\nsteps 4\nmap locked : alice | bob | carol -> bool = false\nvar busy\ninit not busy\n"
        "action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy\n"
        "action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy\n"
        "forbid locked[alice] and locked[bob]\n"
    ),
    "violation": (
        "mode bmc\nsteps 3\nmap st : a | b -> idle | busy = idle\nmap n : -1..1 -> 0..3 = 0\nset s : 0..2 = {1}\n"
        "action go(k in st): st[k] == idle => next.st[k] == busy and next.n[0] == n[0] + 1\n"
        "action add(i in s): not s[i] => next.s[i]\nforbid st[a] == busy and st[b] == busy and s[0]\n"
    ),
    "vacuous": _map_bmc("map m : a | b -> bool = false\ninit m[a]\nforbid m[b]\n"),
    "cti": (
        "mode induction\nsteps 1\nmap m : a | b | c -> bool = false\nmap e : a | b -> x | y = x\n"
        "action ab: m[a] => next.m[b] and next.e[b] == y\naction bc: m[b] => next.m[c]\nforbid m[c]\n"
    ),
    "lasso": (
        "mode ltl\nsteps 3\nmap m : a | b -> bool = false\n"
        "action flip(k in m): true => (next.m[k] <-> not m[k])\neventually m[a] and m[b]\n"
    ),
    "edge_keys": _map_bmc(
        "map m : 9223372036854774784..9223372036854775807 -> bool = false\n"
        "set lo : -9223372036854775808..-9223372036854775808 = {-9223372036854775808}\n"
        "map w : -512..511 -> bool = false\n"
        "action t: true => next.m[9223372036854775807] and next.w[-512]\n"
        "forbid m[9223372036854775807] and w[-512] and lo[-9223372036854775808]\n",
        1,
    ),
    # 4301 zeros then 1 is key 1 (`_norm_int`, no int() on unbounded text).
    "long_key": _map_bmc("set m : 0..1\nforbid m[" + "0" * 4301 + "1]\n"),
}

_MAP_ERROR_BODIES = (
    # declarations and defaults
    "map m : a | a -> bool\n", "map m : a | b\n", "map m : a | b -> x | x\n", "var m\nmap m : a -> bool\n",
    "map m : a -> bool\nvar m\n", "map m : a -> bool\nset m : a\n", "map m : a | true -> bool\n",
    "map m : a -> bool = maybe\n", "map m : a -> 0..3 = 4\n", "map m : a -> x | y = z\n", "set s : a | b = {c}\n",
    "set s : a | b = {a, a}\n", "set s : a | b = a\n", "set s : a | b = {a,}\n", "set s : 0..2 = {+1, 01}\n",
    "map m : 0..63 -> 0..1023\n", "map m : a -> bool =\n", "map 1m : a -> bool\n", "map m : a | é -> bool\n",
    "map m : a -> 0..3 = 99999999999999999999999\n",
    # key ranges: width 1025, reversed, i64 + 1 / - 1, oversized literals, non-ASCII digits
    "map m : -512..512 -> bool\n", "map m : 3..1 -> bool\n",
    "map m : 9223372036854775807..9223372036854775808 -> bool\n",
    "map m : -9223372036854775809..-9223372036854775808 -> bool\n",
    "map m : -00009223372036854775809..1 -> bool\n", "map m : 99999999999999999999999999999999999999999..1 -> bool\n",
    "map m : 1..x -> bool\n", "map m : ١..3 -> bool\n", "map m : 0..1 -> -2..1022\n",
    # reads
    "map m : a | b -> bool\nforbid m[c]\n", "map m : 0..3 -> bool\nforbid m[4]\n", "map m : 0..3 -> bool\nforbid m[x]\n",
    "map m : a | b -> bool\nvar a\nforbid m[a]\n", "map m : a | b -> bool\nforbid m\n", "var x\nforbid x[a]\n",
    "forbid y[a]\n", "map m : a -> bool\nforbid m[a b]\n", "map m : a -> bool\nforbid m[a][a]\n",
    "map m : a -> x | y\nforbid m[a]\n", "map m : a -> bool\nforbid m[a\n", "map m : a -> bool\nforbid m [a]\n",
    "map m : a -> 0..3\nforbid m[a] == 7\n", "map m : a -> x | y\nmap n : a -> x | z\nforbid m[a] == n[a]\n",
    "map m : a -> 0..3\nvar v\nforbid v == m\n", "map m : a | b -> bool\naction x: true => unchanged(m) and havoc(m[a])\n",
    "map m : a -> bool\naction t: true => unchanged(next.m[a])\n", "map m : a -> bool\nforbid true\nbogus @0.0 here\n",
    # indexed actions
    "var k\nmap m : a -> bool\naction x(k in m): true => true\n", "map m : a | k -> bool\naction x(k in m): true => true\n",
    "enum e = k | z\nmap m : a -> bool\naction x(k in m): true => true\n",
    "map m : a -> bool\naction x(not in m): true => true\n",
    "map m : a -> bool\naction y: true => true\naction x(y in m): true => true\n",
    "map m : a -> bool\naction x(k in q): true => true\n", "map m : a -> bool\naction x(k in m, j in m): true => true\n",
    "map m : a -> bool\naction x(k): true => true\n",
    "map m : a | b -> bool\nmap n : a | c -> bool\naction x(k in m): true => next.n[k]\n",
    "map m : 0..1 -> bool\nmap n : 0..2 -> bool\naction x(k in m): true => next.n[k]\n",
    "map m : a -> bool\naction x(k in m): true => true\naction x: true => true\n",
    "map m : a | b -> x | y\naction x(k in m): m[k] => true\n",
    "map m : 0..1023 -> bool\n" + "".join(f"action a{i}(k in m): true => true\n" for i in range(5)),
    # size estimate (design §6): 1024 instances plus an untouched 1024-cell map; action exclusivity
    "map m : 0..1023 -> bool\nmap u : 0..1023 -> bool\naction set(k in m): not m[k] => next.m[k]\n",
    # ... and at the real limit (250,000, #128): 256 instances plus an untouched 256-cell map cross it through F
    "map m : 0..255 -> bool\nmap u : 0..255 -> bool\naction set(k in m): not m[k] => next.m[k]\n",
    "map m : 0..1023 -> 0..1\nmap n : 0..1023 -> 0..1\naction a(k in m): m[k] == 0 => next.m[k] == 1\n"
    "action b(k in m): m[k] == 1 => next.m[k] == 0\naction c(k in n): n[k] == 1 => next.n[k] == 0\n",
    # Review fixes (3cab8ec): S over the limit before one-hot is built; a `<->` chain at the
    # nesting limit (Issue #126; iterative cost, saturated); internal names written in a spec (maps or not, and as an
    # action name); a non-ASCII head before `[`; unbounded integer keys and range endpoints.
    "".join(f"map m{i} : a -> 0..1023\n" for i in range(8)),
    "set m : a\naction a: true => " + " <-> ".join(["next.m[a]"] * 100) + "\n",
    "set m : a\nforbid @0.0\n", "var x\nforbid @0.0\n", "set m : a\naction @a0.0: true => true\n",
    "var x\nforbid x # @0.0 in a comment is fine\nbogus @a12.34 here\n",
    "set m : 0..1\nforbid é[0]\n", "set m : 0..1\nforbid aé[0]\n", "var a\nforbid aα\n",
    "set m : 0..1\nforbid m[" + "9" * 5000 + "]\n", "set m : 0.." + "9" * 5000 + "\n",
    "map m : a -> 0..2 = " + "9" * 40 + "\n",
)
# Reference commit 481f10f (feat/issue119-phase1): no spaces around `..` in map ranges, and an enum value
# that is also a map name is ambiguous. Compared three-way once this tree's bmc_compiler.py has that
# commit; until then the native output is pinned to the texts that commit prints.
_MAP_481F10F_CASES = (
    ("map m : 0 .. 3 -> bool\nforbid false\n", "line 3: Invalid key range '0 .. 3' in 'map m : 0 .. 3 -> bool'"),
    ("map m : 0..1 -> 0.. 1\nforbid false\n", "line 3: Invalid value range '0.. 1' in 'map m : 0..1 -> 0.. 1'"),
    (
        "map s : a -> m | x\nmap m : a -> bool\nforbid s[a] == m\n",
        "line 5: Ambiguous identifier 'm' in 's[a]==m': matches both an enum value of 's[a]' and declared map 'm'",
    ),
)


def _python_has_481f10f() -> bool:
    import bmc_compiler

    return bmc_compiler._MAP_RANGE_RE.pattern == r"(-?\d+)\.\.(-?\d+)"


_MAP_FAIRNESS_BASE = "mode ltl\nsteps 2\nmap m : a | b -> bool\naction x(k in m): true => next.m[k]\neventually m[a]\n"


def _map_error_specs() -> list[str]:
    specs = [_map_bmc(body + "forbid false\n") for body in _MAP_ERROR_BODIES]
    specs += [_MAP_FAIRNESS_BASE + line + "\n" for line in ("fair x", "weak_fair x", "strong_fair x", "fair x(a)")]
    return specs


def _run_py_backend(args: list[str], backend: str, preexec_fn=None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("XIRYU_NO_RUST_FORGE", None)
    env.pop("XIRYU_REQUIRE_RUST_FORGE", None)
    env["XIRYU_REQUIRE_RUST_FORGE" if backend == "rust" else "XIRYU_NO_RUST_FORGE"] = "1"
    return _run_raw([sys.executable, str(XIRYU_PY), *args], stdin_text=None, cwd=REPO, env=env, timeout=120,
                    preexec_fn=preexec_fn)


class XryMapsCliParityTest(unittest.TestCase):
    """Issue #119: `xiryu check` on map specs is byte-identical (stdout, stderr, exit code) between the native
    binary, xiryu.py with the Rust forge, and xiryu.py without it; traces show public names (`m[k]`)."""

    def _assert_three_way(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        rs = _run_rs(_find_native_xiryu(), args)
        for backend in ("rust", "python"):
            py = _run_py_backend(args, backend)
            got = (rs.returncode, rs.stdout, rs.stderr)
            want = (py.returncode, py.stdout, py.stderr)
            self.assertEqual(got, want, f"native vs xiryu.py ({backend} forge) for {args!r}")
        return rs

    def test_verdicts_and_public_traces(self) -> None:
        expect = {"verified": 0, "violation": 1, "vacuous": 3, "cti": 3, "lasso": 1, "edge_keys": 1, "long_key": 1}
        with tempfile.TemporaryDirectory() as td:
            for name, text in _MAP_VERDICT_SPECS.items():
                p = Path(td) / f"{name}.xry"
                p.write_text(text, encoding="utf-8")
                for extra in ([], ["--full-trace"]):
                    with self.subTest(spec=name, extra=extra):
                        rs = self._assert_three_way(["check", *extra, str(p)])
                        self.assertEqual(rs.returncode, expect[name], rs.stdout + rs.stderr)
                        self.assertNotIn("@", rs.stdout + rs.stderr)
            out = self._assert_three_way(["check", str(Path(td) / "violation.xry")]).stdout
            self.assertIn("Step 0: st[a]==idle, st[b]==idle, n[-1]==0, n[0]==0, n[1]==0, s[1]", out)
            self.assertIn("Counterexample-to-Induction", self._assert_three_way(["check", str(Path(td) / "cti.xry")]).stdout)
            self.assertIn("[LOOP START]", self._assert_three_way(["check", str(Path(td) / "lasso.xry")]).stdout)
            self.assertIn("m[9223372036854775807]", self._assert_three_way(["check", str(Path(td) / "edge_keys.xry")]).stdout)
            # `check --json` is produced by xiryu.py for both CLIs; its trace uses public names too.
            rs = self._assert_three_way(["check", "--json", str(Path(td) / "violation.xry")])
            self.assertIn('"st[a]"', rs.stdout)
            self.assertNotIn("@", rs.stdout)

    def test_every_spec_error_is_identical(self) -> None:
        specs = _map_error_specs()
        with tempfile.TemporaryDirectory() as td:
            paths = []
            for i, text in enumerate(specs):
                p = Path(td) / f"e{i:03d}.xry"
                p.write_text(text, encoding="utf-8")
                paths.append(str(p))
            # One multi-spec run carries every message (stdout); single-spec runs pin the stream and exit code.
            rs = self._assert_three_way(["check", *paths])
            self.assertEqual(rs.returncode, 2)
            self.assertEqual(rs.stdout.count("[xiryu] SPEC ERROR: "), len(specs), rs.stdout)
            # Internal names appear only where the spec itself wrote one (reported as written).
            for line in rs.stdout.splitlines():
                if "@" in line:
                    self.assertIn("is an internal name and cannot be written in a spec", line)
            self.assertIn("'@a0.0' is an internal name", rs.stdout)
            self.assertIn("S=4190216 value exclusivity", rs.stdout)
            self.assertIn("A=1 action exclusivity, B=250000 ", rs.stdout)
            self.assertIn("F=0 frames, A=523777 action exclusivity, B=0 ", rs.stdout)
            self.assertIn("F=217686 frames, A=32641 action exclusivity, B=424 ", rs.stdout)
            for p in (paths[0], paths[21], paths[-1]):
                rs = self._assert_three_way(["check", p])
                self.assertEqual(rs.returncode, 2)
                self.assertEqual(rs.stdout, "")
                self.assertTrue(rs.stderr.startswith("[xiryu] SPEC ERROR: "), rs.stderr)

    def test_range_spacing_and_map_name_ambiguity(self) -> None:
        three_way = _python_has_481f10f()
        with tempfile.TemporaryDirectory() as td:
            for i, (body, msg) in enumerate(_MAP_481F10F_CASES):
                p = Path(td) / f"r{i}.xry"
                p.write_text(_map_bmc(body), encoding="utf-8")
                with self.subTest(body=body, three_way=three_way):
                    if three_way:
                        rs = self._assert_three_way(["check", str(p)])
                    else:
                        rs = _run_rs(_find_native_xiryu(), ["check", str(p)])
                    self.assertEqual((rs.returncode, rs.stdout), (2, ""))
                    self.assertEqual(rs.stderr, f"[xiryu] SPEC ERROR: {p.name}:{msg[len('line '):]}\n")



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


class StructureMapsCliParityTest(unittest.TestCase):
    """Issue #119: `xiryu structure` on map / set / indexed-action specs is byte-identical (stdout, stderr,
    exit code) between the native binary, xiryu.py with the Rust forge and xiryu.py without it, for every
    check, --actions / --symmetry by public name, and every refusal (unresolvable or internal names,
    unbalanced brackets)."""

    SPECS = {
        "locks": _MAP_VERDICT_SPECS["verified"],
        "mixed": (
            "mode bmc\nsteps 2\nmap c : -1..1 -> 0..2 = 0\nmap e : -1..1 -> lo | hi = lo\nset s : a | b = {a}\n"
            "var flag\ninit not flag\naction inc(k in c): c[k] < 2 => next.c[k] == c[k] + 1 and next.e[k] == hi\n"
            "action drop(k in s): s[k] => not next.s[k]\naction raise: not flag => next.flag\n"
            "forbid c[-1] == 2 and s[b]\n"
        ),
        "ltl": _MAP_VERDICT_SPECS["lasso"],
        # Keys spelled like `next` and negative keys (Codex review of PR-B).
        "next": (
            "mode bmc\nsteps 2\nmap m : next_key | nextx | b -> bool = false\nmap c : -1..0 -> 0..2 = 0\nmap n : nextq | nexty -> 0..2 = 0\n"
            "map d : -1..0 -> bool = false\naction go(k in m): true => next.m[k]\n"
            "action up(k in c): c[k] < 2 => next.c[k] == c[k] + 1\naction upn(k in n): n[k] < 2 => next.n[k] == n[k] + 1\nforbid false\n"
        ),
    }
    NEXT_ARGS = (
        ["--checks", "none", "--monotone", "m[next_key]", "--monotone", "m[nextx] or m[b]", "--monotone", "d[-1]",
         "--monotone", "c[-1] + n[nexty]", "--conserve", "c[-1] + n[nexty]"],
        ["--checks", "scc", "--terminal", "m[next_key] and m[nextx]"],
        ["--checks", "none", "--symmetry", "m[next_key]:m[nextx]", "--symmetry", "m[next_key]:m[b],c[-1]:c[0],n[nextq]:n[nexty]"],
        ["--actions", "go(next_key),up(-1),upn(nextq)"],
        # refusals (from here on)
        ["--checks", "none", "--monotone", "next.m[b]"], ["--checks", "none", "--monotone", "next.n[nexty] + 1"],
        ["--checks", "none", "--terminal", "next.m[nextx]"], ["--checks", "none", "--monotone", "m[next_key] +"],
        ["--checks", "none", "--monotone", "d[-1] and"], ["--checks", "none", "--monotone", "m[b] -> "],
        ["--checks", "none", "--conserve", "m[next_key]"],
    )
    ARGS = (
        [],
        ["--strict"],
        ["--checks", "commutativity", "--actions", "lock(alice),unlock(bob)"],
        ["--checks", "determinism", "--actions", "lock(alice)", "--actions", " unlock(carol) "],
        ["--checks", "none", "--symmetry", "locked[alice]:locked[bob]", "--symmetry", "locked[alice]:busy"],
        ["--checks", "none", "--monotone", "locked[alice]", "--conserve", "0"],
        ["--checks", "scc", "--terminal", "locked[alice] and locked[bob]"],
        # refusals (from here on): a name is its exact public spelling
        ["--checks", "none", "--symmetry", "locked[alice]:locked[bob],locked[ carol ]:busy"],
        ["--actions", "lock(zed)"], ["--actions", "@a0.0"], ["--actions", "lock(alice,bob)"],
        ["--actions", "lock(alice"], ["--actions", "lock(alice))"], ["--actions", "lock(alice),,unlock(bob)"],
        ["--checks", "none", "--symmetry", "@0.0:@0.1"], ["--checks", "none", "--symmetry", "locked[alice,bob]:busy"],
        ["--checks", "none", "--symmetry", "locked[alice:locked[bob]"],
        ["--checks", "none", "--symmetry", "locked[alice]:locked[zed]"],
        ["--checks", "none", "--terminal", "@0.0 or busy"], ["--checks", "none", "--terminal", "locked[zed]"],
        ["--checks", "none", "--conserve", "locked[alice] + 1"], ["--checks", "none", "--monotone", "busy and"],
    )
    MIXED_ARGS = (
        [],
        ["--actions", "inc(-1),drop(a),raise"],
        ["--checks", "none", "--symmetry", "c[-1]:c[1],e[-1]:e[1]", "--conserve", "c[-1] + c[0] + c[1]",
         "--monotone", "c[0]"],
        ["--checks", "none", "--symmetry", "s[a]:s[b]"],
        ["--checks", "none", "--symmetry", "c[ -1 ]:c[1]"],
        # refusals (from here on)
        ["--actions", "inc(-01)"], ["--checks", "none", "--symmetry", "c[-01]:c[1]"],
    )

    def _three_way(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        rs = _run_rs(_find_native_xiryu(), args)
        for backend in ("rust", "python"):
            py = _run_py_backend(args, backend)
            self.assertEqual(
                (rs.returncode, rs.stdout, rs.stderr), (py.returncode, py.stdout, py.stderr),
                f"native vs xiryu.py ({backend} forge) for {args!r}",
            )
        return rs

    def test_structure_on_map_specs_is_identical(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = {}
            for name, text in self.SPECS.items():
                paths[name] = Path(td) / f"{name}.xry"
                paths[name].write_text(text, encoding="utf-8")
            codes = {}
            for name, arg_list in (("locks", self.ARGS), ("mixed", self.MIXED_ARGS), ("ltl", ([],)),
                                   ("next", self.NEXT_ARGS)):
                for args in arg_list:
                    with self.subTest(spec=name, args=args):
                        rs = self._three_way(["structure", str(paths[name]), *args])
                        codes[(name, tuple(args))] = rs.returncode
                        if rs.returncode == 2:
                            self.assertEqual(rs.stdout, "")
                            self.assertTrue(rs.stderr.startswith("[xiryu] "), rs.stderr)
                        else:
                            self.assertEqual(rs.stderr, "")
                            self.assertNotIn("does not support", rs.stdout)
            # Every refusal is exit 2 with no verdict; the audits themselves give a verdict.
            self.assertEqual({k: v for k, v in codes.items() if v == 2}.keys(),
                             {("locks", tuple(a)) for a in self.ARGS[7:]}
                             | {("mixed", tuple(a)) for a in self.MIXED_ARGS[5:]}
                             | {("next", tuple(a)) for a in self.NEXT_ARGS[4:]})


# Issue #119 Phase 1b: quantifiers `forall` / `exists` / `count` over map keys. Python is the specification.
_QUANT_VERDICT_SPECS = {
    # Design §3.4 example: every cell is free, so the forbid is violable in one step.
    "review": _map_bmc("map m : a | b -> bool = false\naction t: true => count(k in m: next.m[k]) >= 0\nforbid m[a]\n", 1),
    "verified": _map_bmc(
        "map locked : alice | bob | carol -> bool = false\n"
        "action lock(k in locked): count(j in locked: locked[j]) == 0 => next.locked[k]\n"
        "action unlock(k in locked): locked[k] => not next.locked[k]\n"
        "action reset: exists(j in locked: locked[j]) => forall(j in locked: not next.locked[j])\n"
        "invariant count(j in locked: locked[j]) <= 1\n", 4),
    "violation": _map_bmc(
        "map st : a | b | c | d -> idle | busy = idle\nset s : 0..3 = {}\n"
        "action go(k in st): count(j in st: st[j] == busy) != 2 => next.st[k] == busy\n"
        "action add(k in s): forall(j in s: not s[j]) => next.s[k]\n"
        "forbid count(j in st: st[j] == busy) == 2 and exists(j in s: s[j])\n", 4),
    "cti": "mode induction\nsteps 1\nmap m : 0..3 -> bool = false\naction shift: count(j in m: m[j]) <= 4 => "
           "not next.m[0] and next.m[1] == m[0] and next.m[2] == m[1] and next.m[3] == m[2]\n"
           "invariant exists(j in m: not m[j]) and not m[3]\n",
    "lasso": "mode ltl\nsteps 3\nset s : a | b = {}\naction add(k in s): not s[k] => next.s[k]\n"
             "action drop(k in s): s[k] => not next.s[k]\neventually forall(k in s: s[k])\n",
    "nested": _map_bmc("set s : 0..2 = {0}\nmap n : 0..2 -> 0..2 = 0\n"
                       "action up(k in n): forall(j in s: s[j] -> n[j] <= n[k]) and n[k] < 2 => next.n[k] == n[k] + 1\n"
                       "forbid exists(j in s: exists(i in n: s[j] and n[i] == 2 and count(h in n: n[h] > 0) == 1))\n", 3),
}
_QUANT_ERROR_BODIES = (
    "map m : a | b -> bool\nvar x\nforbid forall(k in x: true)\n",
    "map m : a | b -> bool\nforbid forall(a in m: true)\n",
    "map m : a | b -> bool\nvar x\nforbid exists(x in m: true)\n",
    "enum e = idle | busy\nmap m : a | b -> bool\nforbid forall(idle in m: true)\n",
    "map m : a | b -> bool\nforbid forall(true in m: true)\n",
    "map m : a | b -> bool\nforbid forall(k in m: exists(k in m: m[k]))\n",
    "map m : a | b -> bool\naction x(k in m): forall(k in m: m[k]) => true\nforbid false\n",
    "map m : a | b -> bool\nforbid forall(k in m: k)\n",
    "map m : a | b -> idle | busy\nforbid exists(k in m: m[k] == k)\n",
    "map m : a | b -> bool\naction x: true => forall(j in m: forall(k in m: m[k] <-> next.j))\n",
    "map m : a | b -> bool\nmap n : 0..1 -> bool\nforbid forall(k in m: n[k])\n",
    "map m : a | b -> bool\naction x: true => forall(k in m: havoc(m[k]))\n",
    "map m : a | b -> bool\naction x: exists(k in m: havoc(m[k])) => true\n",
    "map m : a | b -> bool\nforbid count(k in m: m[k])\n",
    "map m : a | b -> bool\nvar x\nforbid count(k in m: m[k]) >= x\n",
    "map m : a | b -> bool\nforbid 1 <= count(k in m: m[k])\n",
    "map m : a | b -> bool\nforbid (count(k in m: m[k]) + 1 >= 2)\n",
    "map m : a | b -> bool\nforbid forall(k in m: m[k]\n",
    "map m : a | b -> bool\nforbid forall(k in m: )\n",
    "map m : a | b -> bool\nforbid forall(k in m m[k])\n",
    "var x\nvar y\nforbid x: y\n", "var x\nforbid x:y\n", "map m : a -> bool\nforbid forall(k in next.m: true)\n",
    "map c : a | b -> 0..2\nforbid forall(k in c: c[k] == 7)\n",
    "set s : 0..1023\nforbid forall(k in s: exists(j in s: s[k] and s[j]))\n",
    "set s : 0..19\nforbid count(k in s: s[k]) == 10\n", "set s : 0..19\nforbid count(k in s: s[k]) < 11\n",
    "set w : 0..315\nforbid count(k in w: w[k]) >= 314\n",
    "set m : a | b\naction t: true => forall(k in m: unchanged(m[k])) and havoc(m[a])\n",
    "set m : 0..15\n" + "".join(f"action a{i}: count(k in m: m[k]) == 7 => count(k in m: next.m[k]) == 8\n" for i in range(12)),
)


class XryQuantifierCliParityTest(unittest.TestCase):
    """Issue #119 Phase 1b: `xiryu check` and `xiryu structure` on quantified specs are byte-identical between the
    native binary, xiryu.py with the Rust forge, and xiryu.py without it (verdicts, traces, every SPEC ERROR)."""

    _assert_three_way = XryMapsCliParityTest._assert_three_way

    def test_verdicts_and_traces(self) -> None:
        expect = {"review": 1, "verified": 0, "violation": 1, "cti": 3, "lasso": 1, "nested": 1}
        with tempfile.TemporaryDirectory() as td:
            for name, text in _QUANT_VERDICT_SPECS.items():
                p = Path(td) / f"{name}.xry"
                p.write_text(text, encoding="utf-8")
                for extra in ([], ["--full-trace"], ["--json"]):
                    with self.subTest(spec=name, extra=extra):
                        rs = self._assert_three_way(["check", *extra, str(p)])
                        self.assertEqual(rs.returncode, expect[name], rs.stdout + rs.stderr)
                        self.assertNotIn("@", rs.stdout + rs.stderr)

    def test_every_spec_error_is_identical(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = []
            for i, body in enumerate(_QUANT_ERROR_BODIES):
                text = _map_bmc(body if "forbid" in body else body + "forbid false\n")
                p = Path(td) / f"q{i:02d}.xry"
                p.write_text(text, encoding="utf-8")
                paths.append(str(p))
            rs = self._assert_three_way(["check", *paths])
            self.assertEqual(rs.returncode, 2)
            self.assertEqual(rs.stdout.count("[xiryu] SPEC ERROR: "), len(paths), rs.stdout)
            self.assertNotIn("@", rs.stdout)
            for msg in ("which is not a declared map or set", "is a key of map 'm'", "is an enum value",
                        "already bound by an enclosing quantifier", "can only be used as a map key",
                        "is not allowed inside `forall(...)`", "must be compared with an integer constant",
                        "cannot be used in an integer expression", "more than 4096 key combinations",
                        "threshold 10 of 20 exceeds", "threshold 11 of 20 exceeds", "expand to more than 4000000 terms",
                        "CNF clauses per transition", "'c[a]==7'"):
                self.assertIn(msg, rs.stdout)
            for p in (paths[0], paths[-1]):
                rs = self._assert_three_way(["check", p])
                self.assertEqual((rs.returncode, rs.stdout), (2, ""))

    def test_review_findings(self) -> None:
        # Codex review of 879f115: nested expansion size, quantifier depth (just below / above / far above the
        # limit), and fairness over a quantifier next to an indexed action named `exists`.
        def nested(depth: int, tail: str = "") -> str:
            return _map_bmc("set s : a\nforbid " + "".join(f"forall(i{i} in s: " for i in range(depth)) + "s[a]"
                            + ")" * depth + "\n" + tail, 1)

        fair = ("mode ltl\nsteps 2\nset m : a | b\naction exists(k in m): true => next.m[k]\neventually m[a]\n"
                "{}\n")
        cases = (
            (_map_bmc("set s : 0..11\nforbid count(i in s: count(j in s: s[j]) >= 6) >= 6\n", 1), 2,
             "expand to more than 4000000 terms"),
            (_map_bmc("set s : 0..11\nforbid count(i in s: count(j in s: s[j]) >= 2) >= 2\n", 1), 1, None),
            (nested(16), 1, None),
            (nested(17), 2, "Quantifiers are nested more than 16 deep (at `forall(i16 in s: ...)`)"),
            (nested(150, "forbid missing\n"), 2, "Expression nesting depth 151 exceeds the limit of 100"),
            (fair.format("fair exists(j in m: m[j])"), 1, None),
            (fair.format("weak_fair exists(j in m: m[j]) -> m[a]"), 0, None),
            (fair.format("strong_fair exists (j in m: m[j]) -> m[b]"), 1, None),
            (fair.format("fair exists(a)"), 2, "`fair` on indexed action 'exists' is not supported yet"),
            (_map_bmc("set m : a | b\nint ni 0..3\nforbid ni == count(k in m: m[k])\n", 1), 2,
             "`count(...)` cannot be used in an integer expression"),
        )
        with tempfile.TemporaryDirectory() as td:
            for i, (text, rc, msg) in enumerate(cases):
                p = Path(td) / f"r{i}.xry"
                p.write_text(text, encoding="utf-8")
                with self.subTest(case=i):
                    rs = self._assert_three_way(["check", str(p)])
                    self.assertEqual(rs.returncode, rc, rs.stdout + rs.stderr)
                    if msg is not None:
                        self.assertIn(msg, rs.stdout + rs.stderr)
                    self.assertNotIn("Traceback", rs.stdout + rs.stderr)

    def test_review_round2(self) -> None:
        # Codex review of 6ed24cf: the cap at exactly 4,000,000 and 4,000,001 in both orders (a trailing
        # `forbid missing` shows the formula was accepted without running the solver), and copies charged
        # before a constant `count` is folded (design choice: the cap bounds expansion work).
        import test_xry_quantifiers as tq

        cases = []
        for first in (False, True):
            cases.append((tq.order_spec(0, first) + "forbid missing\n", "6: Undeclared variable 'missing'"))
            cases.append((tq.order_spec(1, first) + "forbid missing\n", "5: Quantifiers in `forbid` expand"))
        cases.append((_map_bmc("set s : 0..99\nset t : a | b\nforbid count(u in t: count(i in s: not s[i]"
                               + " and s[i]" * 101 + ") >= 2) >= 0\n", 1), "5: Quantifiers in `forbid` expand"))
        with tempfile.TemporaryDirectory() as td:
            for i, (text, msg) in enumerate(cases):
                p = Path(td) / f"o{i}.xry"
                p.write_text(text, encoding="utf-8")
                with self.subTest(case=i):
                    rs = self._assert_three_way(["check", str(p)])
                    self.assertEqual(rs.returncode, 2, rs.stdout + rs.stderr)
                    self.assertIn(msg, rs.stdout + rs.stderr)

    def test_review_round3_under_a_memory_limit(self) -> None:
        # Codex review of 1b01e89, every frontend limited to 1 GiB of address space (Linux):
        # - `count` terms share their copies: each lowered `unchanged(...)` body copied into all 48,620 terms
        #   aborted the native binary before the clause estimate rejected the action;
        # - a `forbid` with such a count (no estimate) is expanded only after every line is checked;
        # - folded nested counts are charged their work for the whole formula (17 keys over the cap, 16 within);
        # - error precedence: the depth error comes before a bad key inside a quantifier body, after one outside.
        # The limit makes a regression fail fast; it is applied on Linux only (macOS does not enforce RLIMIT_AS and
        # Windows has no preexec_fn), and the cases run unlimited elsewhere so that no platform skips them.
        import test_xry_quantifiers as tq

        limit = None
        if sys.platform.startswith("linux"):
            import resource

            def limit() -> None:
                resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))

        big = "map m : 1..18 -> 0..159\n"
        cases = [
            (_map_bmc(big + "action a: true => count(k in m: unchanged(m[k])) >= 9\nforbid false\n", 1),
             "(counted before stopping: S=228978 value exclusivity, F=0 frames, A=1 action exclusivity, B=21022 "),
            (_map_bmc("set m : 1..18\naction a: true => count(k in m: unchanged(m)) >= 9\nforbid false\n", 1),
             "(counted before stopping: S=0 value exclusivity, F=0 frames, A=1 action exclusivity, B=250000 "),
            # Eight `forbid`s at the largest size under the native property limit (#136: 3,991,417 clauses each;
            # expanded at once they need more than 1 GiB); the #136 report itself (18 keys of 0..159) is now
            # rejected on its own line, see tests/test_native_property_limit.py.
            (_map_bmc("map m : 1..14 -> 0..54\nint n 0..54\n" + "forbid count(k in m: m[k] == n) >= 7\n" * 8
                      + "forbid unknown\n", 1),
             "13: Undeclared variable 'unknown'"),
            (_map_bmc("set s : a | b\nforbid " + "not " * 99 + "forall(i in s: s[z])\n", 1),
             "4: Expression nesting depth 101 exceeds the limit of 100"),
            (_map_bmc("set s : a | b\nforbid " + "not " * 100 + "s[z] and forall(i in s: s[i])\n", 1),
             "4: Key 'z' in 's[z]' is not a key of map 's'"),
            (_map_bmc("set s : a | b\nforbid " + "not " * 100 + "s[a] and forall(i in s: s[i])\n", 1),
             "4: Expression nesting depth 101 exceeds the limit of 100"),
        ]
        for siblings in (False, True):
            cases.append((tq.folded_work_spec(17, siblings), "5: Quantifiers in `forbid` expand"))
            cases.append((tq.folded_work_spec(16, siblings) + "forbid missing\n", "6: Undeclared variable 'missing'"))
        with tempfile.TemporaryDirectory() as td:
            for i, (text, msg) in enumerate(cases):
                p = Path(td) / f"r{i}.xry"
                p.write_text(text, encoding="utf-8")
                with self.subTest(case=i):
                    rs = _run_rs(_find_native_xiryu(), ["check", str(p)], preexec_fn=limit)
                    self.assertEqual(rs.returncode, 2, rs.stdout + rs.stderr)
                    self.assertIn(msg, rs.stdout + rs.stderr)
                    for backend in ("rust", "python"):
                        py = _run_py_backend(["check", str(p)], backend, preexec_fn=limit)
                        self.assertEqual((rs.returncode, rs.stdout, rs.stderr), (py.returncode, py.stdout, py.stderr),
                                         backend)

    def test_characters_around_binders(self) -> None:
        # #127 tokenizer (ASCII names, Python's isspace, `printable` quoting) with quantifiers: the same message,
        # and the same order (control character, then other characters, then depth, then binder, then key).
        x = "\U0002EBF0"
        rows = (
            ("forall(\u00e9 in s: s[\u00e9])", "Unexpected token starting at '\u00e9 in s: s[\u00e9])'"),
            ("forall\u00e9(k in s: s[k])", "Unexpected character '\u00e9' in expression"),
            (f"forall(k{x} in s: s[k])", "Unexpected character '\\U0002ebf0' in expression 'forall(k\\U0002ebf0 in s"),
            (f"forall(k in s{x}: s[k])", "Unexpected character '\\U0002ebf0'"),
            (f"forall(k in s: s[{x}])", "Invalid map key in 's[\\U0002ebf0]'"),
            (f"exists(k in s: s[k{x}])", "Invalid map key in 's[k\\U0002ebf0]'"),
            ("count(k in s: s[k]) >= \u0661", "Unexpected token starting at '\u0661'"),
            ("forall(k\x1cin s: s[k])", "control or line-separator character U+001C is not allowed"),
            ("forall(\x1dk in s: s[k])", "control or line-separator character U+001D is not allowed"),
            ("forall(k in s:\x1es[k])", "control or line-separator character U+001E is not allowed"),
            ("forall(k in s\x1f: s[k])", "control or line-separator character U+001F is not allowed"),
            ("forall(k\u00a0in s: s[k])", None),
            ("forall(k in\u3000s: s[k])", None),
            ("forall\u2000(k in s: s[k])", None),
            ("count(k in s: s[k])\u00a0>=\u30001", None),
            ("not " * 100 + "forall(\u00e9 in s: s[\u00e9])", "Unexpected token starting at '\u00e9 in s"),
            ("not " * 100 + "forall(k\x1cin s: s[k])", "control or line-separator character U+001C"),
            ("forall(s in s: s[z])", "Bound variable 's' of `forall` is a declared variable or map"),
            ("forall(k in s: s[z]) and " + "not " * 100 + "x", "Expression nesting depth 101"),
            ("forall(k in s: s[z])", "Key 'z' in 's[z]' is not a key of map 's'"),
        )
        with tempfile.TemporaryDirectory() as td:
            for i, (expr, msg) in enumerate(rows):
                p = Path(td) / f"c{i}.xry"
                p.write_text(_map_bmc("set s : a | b\nvar x\nforbid " + expr + "\n", 1), encoding="utf-8")
                with self.subTest(row=i, expr=expr[-40:]):
                    rs = self._assert_three_way(["check", str(p)])
                    if msg is None:
                        self.assertEqual(rs.returncode, 1, rs.stdout + rs.stderr)
                    else:
                        self.assertEqual(rs.returncode, 2, rs.stdout + rs.stderr)
                        self.assertIn(f"c{i}.xry:5: {msg}", rs.stdout + rs.stderr)

    def test_deep_parentheses_inside_quantifiers(self) -> None:
        # 16 quantifiers with 10 parentheses each: exit 2 with no traceback in every frontend once the
        # expression-depth limit of #126 is merged (expected to fail until then; see test_xry_quantifiers).
        import test_xry_quantifiers as tq

        expr = "".join(f"forall(i{i} in s: " + "(" * 10 for i in range(16)) + "s[a]" + ")" * (11 * 16)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "deep.xry"
            p.write_text(_map_bmc("set s : a\nforbid " + expr + "\n", 1), encoding="utf-8")
            outs = [_run_rs(_find_native_xiryu(), ["check", str(p)])]
            outs += [_run_py_backend(["check", str(p)], b) for b in ("rust", "python")]

        def check() -> None:
            for r in outs:
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertNotIn("Traceback", r.stdout + r.stderr)

        if tq._EXPR_DEPTH_MERGED:
            check()
        else:
            with self.assertRaises(AssertionError):
                check()

    def test_structure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "q.xry"
            p.write_text(_QUANT_VERDICT_SPECS["verified"], encoding="utf-8")
            for args in ([], ["--strict"], ["--checks", "scc", "--terminal", "forall(j in locked: not locked[j])"],
                         ["--checks", "none", "--monotone", "count(j in locked: locked[j]) <= 1"],
                         ["--checks", "commutativity", "--actions", "lock(alice),reset"],
                         ["--checks", "none", "--symmetry", "locked[alice]:locked[bob]"],
                         ["--checks", "none", "--conserve", "count(j in locked: locked[j]) + 1"],
                         ["--checks", "none", "--terminal", "forall(j in locked: k)"]):
                with self.subTest(args=args):
                    rs = self._assert_three_way(["structure", str(p), *args])
                    self.assertNotIn("@", rs.stdout + rs.stderr)
                    self.assertEqual(rs.returncode == 2, bool(args) and args[-1].endswith(("+ 1", ": k)")),
                                     rs.stdout + rs.stderr)


if __name__ == "__main__":
    unittest.main()
