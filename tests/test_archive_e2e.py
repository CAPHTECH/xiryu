"""Issue #43: the archive-only E2E (tests/archive_e2e.py) against an archive packed from the local build.

The archive is packed with `packaging/package_release.py package` from the built `xiryu-kernel` /
`xiryu-forge-rs` binaries and the CaDiCaL the suite uses, then checked in all three phases (`--quick`:
the Python DSFL gate runs of phase C are left out; release.yml runs them). Fault injection: an
archive missing a file, a broken bundled tool behind a native row, and a README whose coverage
table or demo drifted are all reported.
"""
from __future__ import annotations

import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, cadical_path, requires_cadical, requires_kernel

import archive_e2e as e2e
import package_release as pkg

_EXE = ".exe" if sys.platform == "win32" else ""


def host_platform() -> str:
    system, machine = platform.system(), platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(machine, machine)
    name = {"Linux": "linux", "Darwin": "darwin", "Windows": "windows"}.get(system, system.lower())
    return f"{name}-{arch}"


def build_dirs() -> tuple[Path, Path]:
    """(kernel dir, forge dir) of one cargo profile that has all four binaries (release first)."""
    for prof in ("release", "debug"):
        k = REPO / "xiryu-kernel" / "target" / prof
        f = REPO / "xiryu-forge-rs" / "target" / prof
        if all((k / f"{b}{_EXE}").is_file() for b in ("xiryu-kernel", "xiryu-tt")) and all(
            (f / f"{b}{_EXE}").is_file() for b in ("xiryu", "xiryu-forge")
        ):
            return k, f
    raise AssertionError("xiryu binaries not built (cargo build --release in xiryu-kernel and xiryu-forge-rs)")


def repack(src: Path, dst_dir: Path, replace: dict[str, bytes | None]) -> Path:
    """Copy a .tar.gz archive, dropping (None) or replacing members; same name, so `verify` judges it."""
    dst = dst_dir / src.name
    with tarfile.open(src, "r:gz") as tin, tarfile.open(dst, "w:gz") as tout:
        for m in tin.getmembers():
            if m.name in replace:
                if replace[m.name] is None:
                    continue
                data = replace[m.name]
                m.size = len(data)
                tout.addfile(m, io.BytesIO(data))
            else:
                tout.addfile(m, tin.extractfile(m))
    return dst


@requires_cadical
@requires_kernel
class ArchiveE2ETest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory(prefix="xiryu-archive-test-")
        cls.tmp = Path(cls._td.name)
        cls.platform = host_platform()
        if cls.platform not in pkg.PLATFORMS:
            raise AssertionError(f"host platform {cls.platform} has no release archive")
        kernel_dir, forge_dir = build_dirs()
        cls.archive = pkg.package(cls.platform, kernel_dir, forge_dir, Path(cadical_path()), cls.tmp / "dist")
        cls.readme = (REPO / "README.md").read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._td.cleanup()

    def test_archive_passes_all_phases(self):
        self.assertEqual(e2e.run_e2e(self.archive, REPO, quick=True), [])

    def test_meta_observations_use_bundled_tools_with_unbuilt_checkout(self):
        dist = self.tmp / "obs-bin"
        dist.mkdir()
        pkg._extract(self.archive, dist)
        home = self.tmp / "obs-home"
        shutil.copytree(REPO / "xiryu-forge", home / "xiryu-forge",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        env = e2e._env(python=True, extra={"XIRYU_HOME": str(home), "XIRYU_PYTHON": sys.executable})
        report = self.tmp / "obs.json"
        proc = e2e._run(dist / f"xiryu{_EXE}", ["meta", "--domain", "flags.toml", "mark.dsl",
                        "--obs", "visible.toml", "--json-out", str(report)], env, REPO / "examples/meta_obs")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        row, = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]["mutants"]
        self.assertEqual(row["status"], "DISTINGUISHED", row)
        self.assertEqual(row["input_sequence"], ["finish"])

    def test_phase_c_runs_the_full_gate_unless_quick(self):
        gate = ["domain", "check", "--count", "60", "--fresh-count", "30", "approval_flow"]
        real, ran = e2e._run, []

        def record(exe, argv, *a, **k):
            if isinstance(exe, Path) and argv[:2] == ["domain", "check"]:
                ran.append(list(argv))
                return subprocess.CompletedProcess([str(exe), *argv], 0, "[domain] Gate PASSED\n", "")
            if (argv[:1] == ["check"] and "approval_flow" in argv) or (argv[:1] == ["domain"] and "sql_migration" in argv):
                return subprocess.CompletedProcess([str(exe), *argv], 1, "[xiryu] Result: VIOLATION\n", "")
            return real(exe, argv, *a, **k)

        with mock.patch.object(e2e, "_run", record):
            e2e.run_e2e(self.archive, REPO, phases="C", quick=True)
            self.assertEqual(ran, [])
            e2e.run_e2e(self.archive, REPO, phases="C")
        self.assertEqual(ran, [gate])

    def test_fault_archive_missing_member_is_rejected(self):
        if pkg.is_windows(self.platform):
            self.skipTest("repacks a .tar.gz")
        d = self.tmp / "missing"
        d.mkdir()
        probs = e2e.run_e2e(repack(self.archive, d, {"xiryu-tt": None}), REPO, phases="A")
        self.assertEqual(len(probs), 1, probs)
        self.assertIn("missing: ['xiryu-tt']", probs[0])

    @unittest.skipIf(os.name == "nt", "the stand-in tool is a POSIX shell script")
    def test_fault_broken_tool_behind_native_row_is_caught(self):
        # xiryu-tt still answers the protocol handshake but refuses every proof: only `prove` breaks.
        fake = b'#!/bin/sh\nif [ "$1" = --protocol ]; then echo "xiryu-tt protocol 2"; exit 0; fi\nexit 1\n'
        d = self.tmp / "broken"
        d.mkdir()
        probs = e2e.run_e2e(repack(self.archive, d, {"xiryu-tt": fake}), REPO, phases="A")
        baseline = e2e.run_e2e(self.archive, REPO, phases="A")
        want = "phase A native `prove` `xiryu prove --equiv a and b b and a`: exit 1, want 0"
        self.assertFalse([p for p in baseline if p.startswith(want)], baseline)
        self.assertTrue([p for p in probs if p.startswith(want)], probs)
        # Only the injected fault is new: every other native row still passes.
        self.assertEqual([p for p in probs if p not in baseline and "native `prove`" not in p], [], probs)

    def test_fault_extract_that_writes_nothing_is_caught(self):
        # `domain extract -o` prints the README's success line and exits 0 but writes no file; the
        # committed output in the demo copy must not hide that.
        real = e2e._run

        def no_write(exe, argv, *a, **k):
            if argv[:2] == ["domain", "extract"] and "-o" in argv:
                out = f"[domain-extract] Wrote {argv[argv.index('-o') + 1]}\n"
                return subprocess.CompletedProcess([str(exe), *argv], 0, out, "")
            return real(exe, argv, *a, **k)

        with mock.patch.object(e2e, "_run", no_write):
            probs = e2e.run_e2e(self.archive, None, phases="A")
        self.assertIn("phase A demo: `domain extract` did not write examples/infra/tf_split_sg_extracted.dsl", probs)
        self.assertTrue(any(p.startswith("phase A demo: ['check', '--domain', 'config_policy'") for p in probs), probs)

    def test_phases_must_be_a_subset_of_abc(self):
        for bad in ("", "D", "AD"):
            with self.subTest(bad), self.assertRaises(ValueError):
                e2e.run_e2e(self.archive, REPO, phases=bad)

    def test_delegated_rows_added_later_get_a_generic_check(self):
        # Rows other changes may add: a real xiryu-forge/delegate.py command passes through the generic checks (and is
        # listed in the notes); a command xiryu-forge/delegate.py does not have fails them instead of passing vacuously.
        anchor = "| `test` | delegated |"
        extra = ("| `test source` (again) | delegated | |\n| `frobnicate` | delegated | |\n"
                 "| `trace frob` | delegated | |\n")
        self.assertEqual(self.readme.count(anchor), 1)
        text = self.readme.replace(anchor, extra + anchor, 1)
        notes: list[str] = []
        probs = e2e.run_e2e(self.archive, REPO, phases="AC", readme=text, quick=True, notes=notes)
        # Other rows of the README may be generic too (rows added after this test); only ours are judged.
        for prefix in ("phase A fail-closed: generic check", "phase C: generic check"):
            note = [n for n in notes if n.startswith(prefix)]
            self.assertEqual(len(note), 1, notes)
            for cell in ("`test source` (again)", "`frobnicate`", "`trace frob`"):
                self.assertIn(repr(cell), note[0])
        heads = sorted(p.split(":")[0] for p in probs)
        self.assertEqual(heads, [
            "phase A fail-closed `frobnicate` (generic) `xiryu frobnicate`",  # native: unknown subcommand
            "phase A fail-closed `frobnicate` (generic) `xiryu frobnicate`",
            "phase A fail-closed `trace frob` (generic) `xiryu trace frob`",  # native since #457 Step 3: invalid choice
            "phase A fail-closed `trace frob` (generic) `xiryu trace frob`",
            "phase C `frobnicate` `xiryu frobnicate --help` (generic)",
            "phase C `trace frob` `xiryu trace frob --help` (generic)",  # native & delegate.py both reject unknown trace subcommand
        ], probs)

    def test_fault_readme_drift_is_caught(self):
        # A new native row without an archive case, a row flipped to delegated, and a wrong demo exit code.
        added = self.readme.replace(
            "| `domain init` | native |", "| `domain gc` | native | |\n| `domain init` | native |", 1
        )
        flipped = self.readme.replace("| `domain init` | native |", "| `domain init` | delegated |", 1)
        demo = self.readme.replace("[domain-extract] Wrote examples/infra/tf_split_sg_extracted.dsl\n$ echo $?\n0",
                                   "[domain-extract] Wrote examples/infra/tf_split_sg_extracted.dsl\n$ echo $?\n3", 1)
        for label, text, want in (
            ("added", added, "phase A native `domain gc` `xiryu domain gc --help` (generic): exit 2"),
            ("flipped", flipped, "phase A fail-closed `domain init` (generic)"),
            ("demo", demo, "phase A demo:"),
        ):
            with self.subTest(label):
                self.assertNotEqual(text, self.readme)
                probs = e2e.run_e2e(self.archive, None, phases="A", readme=text)
                self.assertTrue(any(p.startswith(want) for p in probs), probs)



# Stand-in xiryu-forge/delegate.py: resolves the kernels with the checkout's real runner.py (copied into the home, so
# `_REPO_ROOT` is the home) and runs each with --protocol; the stand-in kernels print who they are.
_RESOLVE_STUB = """import os, subprocess, sys
import runner
for b in (runner.KERNEL_BIN, runner.TT_BIN):
    try:
        print(subprocess.run([str(b), "--protocol"], capture_output=True, text=True).stdout.strip())
    except OSError:
        print("<missing>")
"""


def _who(path: Path, name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho {name}\n", encoding="utf-8")
    os.chmod(path, 0o755)


@unittest.skipIf(os.name == "nt", "copies the native binary next to POSIX stand-in kernels")
class DelegationHandsArchiveKernelsTest(unittest.TestCase):
    """The fix phase C found: a delegated run from an unpacked archive uses the archive's kernels
    (XIRYU_KERNEL / XIRYU_TT, as for cadical) only when the checkout in XIRYU_HOME has no kernel build
    of its own (release or debug, as runner._resolve_default_kernel looks); a checkout build keeps
    being used, a user-set value is never replaced, and a checkout build of `xiryu` hands nothing.
    Which kernel really runs is observed through the checkout's real runner.py."""

    def test_which_kernel_the_python_fallback_runs(self):
        _, forge_dir = build_dirs()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            shutil.copytree(REPO / "xiryu-forge", home / "xiryu-forge",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            (home / "xiryu-forge/delegate.py").write_text(_RESOLVE_STUB, encoding="utf-8")
            bindir = root / "bin"
            bindir.mkdir()
            shutil.copy2(forge_dir / "xiryu", bindir / "xiryu")
            _who(bindir / "xiryu-kernel", "archive-kernel")
            _who(bindir / "xiryu-tt", "archive-tt")
            env = {k: v for k, v in os.environ.items() if not k.startswith("XIRYU_")}
            env.update({"XIRYU_HOME": str(home), "XIRYU_PYTHON": sys.executable})

            def ran(exe=bindir / "xiryu", **extra):
                p = subprocess.run([str(exe), "test", "source", "b", "c", "d"], env={**env, **extra}, cwd=root,
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                return p.stdout.splitlines()

            # Plain clone (no xiryu-kernel/target): the archive's kernels.
            self.assertEqual(ran(), ["archive-kernel", "archive-tt"])
            # A checkout build of xiryu hands nothing: runner looks in the (unbuilt) checkout.
            self.assertEqual(ran(forge_dir / "xiryu"), ["<missing>", "<missing>"])
            # User-set values are kept.
            _who(root / "explicit" / "k", "explicit-kernel")
            _who(root / "explicit" / "t", "explicit-tt")
            self.assertEqual(ran(XIRYU_KERNEL=str(root / "explicit" / "k"), XIRYU_TT=str(root / "explicit" / "t")),
                             ["explicit-kernel", "explicit-tt"])
            # The checkout has its own builds: a debug xiryu-tt only, then a release xiryu-kernel too.
            target = home / "xiryu-kernel" / "target"
            _who(target / "debug" / "xiryu-tt", "checkout-debug-tt")
            self.assertEqual(ran(), ["archive-kernel", "checkout-debug-tt"])
            _who(target / "release" / "xiryu-kernel", "checkout-release-kernel")
            self.assertEqual(ran(), ["checkout-release-kernel", "checkout-debug-tt"])
            # A non-executable file is no build (runner needs X_OK), so the archive's kernel is used.
            os.chmod(target / "release" / "xiryu-kernel", 0o644)
            self.assertEqual(ran(), ["archive-kernel", "checkout-debug-tt"])


class WorkflowWiringTest(unittest.TestCase):
    """release.yml runs the archive E2E natively on every release platform.
    ci.yml runs its full suites (macOS arm64 included) only when started by hand (QA). No workflow is scheduled."""

    def test_smoke_partition(self):
        from run_tests import HELP_TEST, SMOKE_TESTS, _discover_test_ids, _smoke_part

        selected = [tid for tid in _discover_test_ids("test_*.py")
                    if any(tid == p or tid.startswith(p + ".") for p in SMOKE_TESTS)]
        self.assertEqual(_smoke_part(selected, "help"), [HELP_TEST])
        ci = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        smoke = ci.split("\n  pr-smoke:\n", 1)[1].split("\n  pr-light:\n", 1)[0]
        # Read the actual matrix even when the optional PyYAML package is absent.
        matrix, = [json.loads(line.removeprefix("      matrix: ")) for line in smoke.splitlines()
                   if line.startswith("      matrix: ")]
        self.assertEqual(set(matrix), {"include"})
        self.assertCountEqual(matrix["include"], [
            {"part": "help", "jobs": 1}, {"part": "a", "jobs": 4}, {"part": "b", "jobs": 4},
        ])
        self.assertIn("tests/run_tests.py --smoke --smoke-part ${{ matrix.part }} -j ${{ matrix.jobs }}", smoke)
        parts = [_smoke_part(selected, row["part"]) for row in matrix["include"]]
        self.assertTrue(all(parts))
        combined = [tid for part in parts for tid in part]
        self.assertCountEqual(combined, selected)
        self.assertEqual(len(combined), len(set(combined)))

    def test_lost_worker_result_fails_run(self):
        import run_tests

        def run_one(tid, *args, **kwargs):
            if tid == "missing":
                raise OSError("worker could not start")
            return {"id": tid, "status": "ok", "tests_run": 1, "duration": 0.0}

        with mock.patch.object(run_tests, "_discover_test_ids", return_value=["missing", "ok"]), \
                mock.patch.object(run_tests, "_run_one_subprocess", side_effect=run_one), \
                mock.patch("threading.excepthook") as hook, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(run_tests.main(["-j", "2"]), 1)
        hook.assert_called_once()
        self.assertIn("ok=1", stdout.getvalue())
        self.assertIn("missing", stderr.getvalue())

    def test_wiring(self):
        wf = REPO / ".github" / "workflows"
        rel = (wf / "release.yml").read_text(encoding="utf-8")
        ci = (wf / "ci.yml").read_text(encoding="utf-8")
        self.assertEqual(rel.count('python tests/archive_e2e.py "$a" --home .'), 1)
        self.assertEqual(rel.count("tests/archive_e2e.py"), 1)
        self.assertNotIn("--emulated", rel)
        self.assertNotIn("native_exec", rel)
        for text in (rel, ci):
            self.assertNotIn("schedule:", text)
        from run_tests import HEAVY_MODULES

        heavy = {"dsl": "-p test_domain_dsl.py", "tv": "-p test_domain_tv.py"}
        self.assertEqual({f"-p {m}.py" for m in HEAVY_MODULES}, set(heavy.values()))
        for selection in heavy.values():
            self.assertIn(f'python3 tests/run_tests.py {selection} | tee "$out"', ci)
            self.assertIn(f"selection: {selection}\n", ci)
        try:
            import yaml  # type: ignore
        except ImportError:
            self.assertIn("full-suite-macos:", ci)
            return
        jobs = yaml.safe_load(ci)["jobs"]
        # QA tier (docs/ci.en.md): every full / heavy job runs only when CI is started by hand, never on a pull
        # request or a push to main; the light tier (pr-light) runs on both of those and not at QA.
        for name in ("verify-suite", "verify-gates", "full-suite", "full-suite-macos", "verify-windows",
                     "full-suite-windows"):
            self.assertEqual(jobs[name]["if"], "github.event_name == 'workflow_dispatch'", name)
        light = jobs["pr-light"]
        self.assertEqual(light["if"], "${{ !cancelled() && github.event_name != 'workflow_dispatch' }}")
        self.assertCountEqual(light["needs"], ["changes", "pr-kernel", "pr-forge", "pr-rust", "pr-smoke"])
        self.assertEqual(jobs["changes"]["if"], "github.event_name == 'pull_request'")
        self.assertIn('if [ "${{ github.event_name }}" = pull_request ]; then', light["steps"][0]["run"])
        self.assertIn("python3 -B tests/check_skill_update.py", [s.get("run") for s in jobs["changes"]["steps"]])
        self.assertIn("python3 -B tests/check_patch_skill.py", [s.get("run") for s in jobs["pr-rust"]["steps"]])
        for name in light["needs"]:
            if name != "changes":
                self.assertEqual(jobs[name]["if"], "github.event_name != 'workflow_dispatch'")
            self.assertIn('test "${{ needs.' + name + '.result }}" = success', light["steps"][0]["run"])
        self.assertEqual(jobs["pr-rust"]["needs"], "pr-kernel")
        smoke = jobs["pr-smoke"]
        self.assertCountEqual(smoke["needs"], ["pr-kernel", "pr-forge"])
        self.assertFalse(smoke["strategy"]["fail-fast"])
        job = jobs["verify-suite"]
        self.assertEqual(job["timeout-minutes"], 45)
        tokimori = "cargo test --locked --manifest-path tests/tokimori/Cargo.toml --target-dir xiryu-forge-rs/target"
        for target in (jobs["pr-rust"], job):
            checks = [s for s in target["steps"] if s.get("run") == tokimori]
            self.assertEqual(len(checks), 1)
            self.assertNotIn("if", checks[0])
            self.assertFalse(checks[0].get("continue-on-error", False))
        # Issue #137: the Rust forge is mandatory, so there is one mode and no forge-selection variable.
        self.assertNotIn("strategy", job)
        self.assertNotIn("RUST_FORGE", ci)
        self.assertNotIn("matrix.mode", ci)

        def suites(job):
            for step in job["steps"]:
                run = step.get("run", "")
                for line in run.splitlines():
                    if not line.startswith("python3 tests/run_tests.py "):
                        continue
                    self.assertIn('grep -Fq "skipped=0" "$out"', run)
                    self.assertIn("set -euo pipefail", run)
                    self.assertEqual(step["env"], {"PYTHONDONTWRITEBYTECODE": "1"})
                    yield step.get("if"), line.split("tests/run_tests.py ")[1]

        self.assertEqual(list(suites(smoke)), [
            (None, '--smoke --smoke-part ${{ matrix.part }} -j ${{ matrix.jobs }} | tee "$out"')
        ])
        fast = '--fast | tee "$out"'
        self.assertCountEqual(suites(job), [(None, fast)])
        linux = jobs["full-suite"]
        self.assertCountEqual(suites(linux), [
            (None, f'{selection} | tee "$out"') for selection in heavy.values()
        ])
        self.assertFalse(any("cargo test" in s.get("run", "") for s in linux["steps"]))
        mac = jobs["full-suite-macos"]
        self.assertEqual(mac["runs-on"], "macos-latest")
        self.assertFalse(mac["strategy"]["fail-fast"])
        self.assertEqual(mac["strategy"]["matrix"], {"include": [
            {"part": "dsl", "selection": heavy["dsl"]},
            {"part": "fast", "selection": "--fast"},
            {"part": "tv", "selection": heavy["tv"]},
        ]})
        self.assertCountEqual(suites(mac), [
            (None, '-v --top-slow 25 ${{ matrix.selection }} 2>&1 | tee "$out" || status=$?'),
        ])
        runs = "\n".join(s.get("run", "") for s in mac["steps"])
        self.assertIn("sh packaging/build_cadical.sh darwin", runs)
        self.assertIn("GITHUB_STEP_SUMMARY", runs)
        self.assertIn('test "$status" -eq 0', runs)
        for command in ("XIRYU_REQUIRE_CADICAL=1 cargo test", "cargo test --workspace"):
            for target, condition in ((job, None), (mac, "matrix.part == 'tv'")):
                self.assertEqual([s.get("if") for s in target["steps"] if command in s.get("run", "")], [condition])
        for target in (linux, mac):
            for command, part in (("domain check approval_flow", "dsl"), ("domain check sql_migration", "dsl"),
                                  ("unittest discover -s tests/differential", "fast")):
                steps = [s for s in target["steps"] if command in s.get("run", "")]
                self.assertEqual(len(steps), 1)
                self.assertEqual(steps[0].get("if"), f"matrix.part == '{part}'" if target is mac else None)
                self.assertEqual(steps[0]["env"], {"PYTHONDONTWRITEBYTECODE": "1"})
                if part == "fast":
                    self.assertIn('! grep -Fq "skipped=" "$out"', steps[0]["run"])
        steps = yaml.safe_load(rel)["jobs"]["build"]["steps"]
        smoke = next(s for s in steps if s.get("name", "").startswith("Smoke-test archive"))
        self.assertNotIn("if", smoke)
        self.assertIn('python tests/archive_e2e.py "$a" --home .', smoke["run"])
        self.assertNotIn("--quick", smoke["run"])


if __name__ == "__main__":
    unittest.main()
