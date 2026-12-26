"""The `xiryu guard` GitHub Action (action.yml + action/guard-action.sh), run locally (Issue #25).

What runs here: the action's shell steps with a locally built native `xiryu` (`xiryu-path`, the same path
the CI job `guard-action-smoke` takes with `uses: ./`), input validation of `version`, changed-only with a
real git history, that inputs are never evaluated as shell code, and static checks of action.yml (no
`${{ }}` inside `run:`, the upload action pinned to a commit SHA). Installing a published release
(`version:` -> install.sh --prebuilt) needs a release that contains `guard` and is not exercised here.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, cadical_path, requires_cadical, requires_kernel
from test_cli_coverage import find_native_xiryu
from test_guard import SAFE_COMPOSE, UNSAFE_COMPOSE, sarif_problems

ACTION = REPO / "action.yml"
SCRIPT = REPO / "action" / "guard-action.sh"
BASH = shutil.which("bash")


def action_text() -> str:
    return ACTION.read_text(encoding="utf-8")


class ActionYamlStaticTest(unittest.TestCase):
    def test_inputs_and_pins(self):
        text = action_text()
        self.assertRegex(text, r"(?m)^  version:\n(?:    .*\n)*?    required: true")
        self.assertRegex(text, r"(?m)^  pack:\n(?:    .*\n)*?    required: true")
        self.assertIn('using: "composite"', text)
        uses = re.findall(r"(?m)^\s*uses:\s*(\S+)", text)
        self.assertTrue(uses)
        for u in uses:
            self.assertRegex(u, r"@[0-9a-f]{40}$", f"{u} must be pinned to a commit SHA")

    def test_no_expression_inside_run_scripts(self):
        # Script injection: `${{ inputs.x }}` must reach shell code only through `env:`.
        lines = action_text().splitlines()
        i = 0
        while i < len(lines):
            m = re.match(r"^(\s*)run:\s*(.*)$", lines[i])
            if m:
                indent, rest = len(m.group(1)), m.group(2)
                body = [rest]
                if rest.strip() in ("|", ">"):
                    j = i + 1
                    while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > indent):
                        body.append(lines[j])
                        j += 1
                for b in body:
                    self.assertNotIn("${{", b, f"expression inside run: line {i + 1}")
            i += 1

    def test_smoke_workflow_pins_third_party_actions(self):
        # Review finding: the smoke workflow used actions/checkout@v4, setup-python@v5, rust-toolchain@stable.
        wf = (REPO / ".github" / "workflows" / "guard-action.yml").read_text(encoding="utf-8")
        uses = [u for u in re.findall(r"(?m)^\s*uses:\s*(\S+)", wf) if not u.startswith("./")]
        self.assertTrue(uses)
        for u in uses:
            self.assertRegex(u, r"@[0-9a-f]{40}$", f"{u} must be pinned to a commit SHA")

    def test_readme_recommends_sha_pinning(self):
        doc = (REPO / "docs" / "guard.en.md").read_text(encoding="utf-8")
        self.assertIn("pin the action to a full commit SHA", doc)
        self.assertIn("uses: CAPHTECH/xiryu@", doc)
        self.assertIn("pin the action to a commit SHA", (REPO / "README.md").read_text(encoding="utf-8"))


@unittest.skipIf(BASH is None or os.name == "nt", "the action runs on Linux/macOS runners (bash)")
class ActionScriptTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.t = Path(self._td.name)
        self.gh_out = self.t / "gh_output"
        self.gh_out.write_text("")

    def tearDown(self):
        self._td.cleanup()

    def script(self, step: str, env: dict, cwd: Path | None = None) -> subprocess.CompletedProcess:
        e = {k: v for k, v in os.environ.items() if not k.startswith(("INPUT_", "GITHUB_", "PR_BASE"))}
        e.update(RUNNER_TEMP=str(self.t), GITHUB_OUTPUT=str(self.gh_out), **env)
        if cadical_path():
            e["XIRYU_CADICAL"] = cadical_path() or ""
        return subprocess.run([BASH, str(SCRIPT), step], cwd=str(cwd or self.t), env=e, capture_output=True,
                              text=True, encoding="utf-8", timeout=600)

    def outputs(self) -> dict[str, str]:
        return dict(ln.split("=", 1) for ln in self.gh_out.read_text().splitlines() if "=" in ln)

    def test_version_must_be_a_pinned_release_tag(self):
        marker = self.t / "PWNED"
        for bad in ("", "latest", "v1", "v1.2", "main", "1.2.3", f"v1.2.3; touch {marker}", "v1.2.3\nv1.2.4", "$(touch PWNED)"):
            with self.subTest(version=bad):
                p = self.script("install", {"INPUT_VERSION": bad})
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("input 'version' must be a pinned release tag", p.stderr)
                self.assertNotIn("xiryu-install", p.stdout)
        self.assertFalse(marker.exists())
        self.assertFalse((self.t / "PWNED").exists())

    @requires_cadical
    @requires_kernel
    def test_run_with_local_binary_writes_outputs_and_sarif(self):
        native = find_native_xiryu()
        work = self.t / "repo"
        (work / "ok").mkdir(parents=True)
        (work / "bad").mkdir()
        (work / "ok" / "compose.yml").write_text(SAFE_COMPOSE)
        (work / "bad" / "compose.yml").write_text(UNSAFE_COMPOSE)
        # Neither the action nor the native configuration path should invoke Python.
        for name in ("python3", "python"):
            stub = self.t / name
            stub.write_text("#!/bin/sh\nexit 99\n")
            stub.chmod(0o755)
        base = {"INPUT_XIRYU_PATH": str(native), "INPUT_PACK": "compose", "XIRYU_HOME": str(REPO),
                "PATH": str(self.t) + os.pathsep + os.environ["PATH"]}
        p = self.script("run", {**base, "INPUT_TARGETS": "ok\n", "INPUT_SARIF_FILE": "out/ok.sarif"}, cwd=work)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outputs()["exit-code"], "0")
        self.gh_out.write_text("")
        p = self.script("run", {**base, "INPUT_TARGETS": " ok \n\n bad \n", "INPUT_SARIF_FILE": "out/all.sarif",
                                "INPUT_STRICT": "true"}, cwd=work)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)  # the step itself succeeds; the last action step fails
        out = self.outputs()
        self.assertEqual(out["exit-code"], "1")
        self.assertEqual(out["sarif-file"], "out/all.sarif")
        doc = json.loads((work / "out" / "all.sarif").read_text())
        self.assertEqual(sarif_problems(doc), [])
        self.assertTrue(any(r["ruleId"] == "compose.no-public-port" for r in doc["runs"][0]["results"]))
        self.assertIn("[guard] FAIL bad/compose.yml", p.stdout)

    @requires_cadical
    @requires_kernel
    def test_writes_github_step_summary_without_python(self):
        native = find_native_xiryu()
        work = self.t / "repo"
        (work / "ok").mkdir(parents=True)
        (work / "bad").mkdir()
        (work / "ok" / "compose.yml").write_text(SAFE_COMPOSE)
        (work / "bad" / "compose.yml").write_text(UNSAFE_COMPOSE)
        for name in ("python3", "python"):
            stub = self.t / name
            stub.write_text("#!/bin/sh\nexit 99\n")
            stub.chmod(0o755)
        summary = self.t / "step_summary.md"
        base = {"INPUT_XIRYU_PATH": str(native), "INPUT_PACK": "compose", "XIRYU_HOME": str(REPO),
                "GITHUB_STEP_SUMMARY": str(summary), "INPUT_SARIF_FILE": "",
                "PATH": str(self.t) + os.pathsep + os.environ["PATH"]}
        p_ok = self.script("run", {**base, "INPUT_TARGETS": "ok\n"}, cwd=work)
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertEqual(self.outputs()["exit-code"], "0")
        self.gh_out.write_text("")
        p_bad = self.script("run", {**base, "INPUT_TARGETS": "bad\n"}, cwd=work)
        self.assertEqual(p_bad.returncode, 0, p_bad.stdout + p_bad.stderr)
        self.assertEqual(self.outputs()["exit-code"], "1")
        text = summary.read_text(encoding="utf-8")
        self.assertIn("### xiryu guard (compose) — PASS", text)
        self.assertIn("### xiryu guard (compose) — FAIL", text)
        self.assertIn("[xiryu] Scope:", text)
        self.assertIn("[guard] Result: PASS", text)
        self.assertIn("[guard] Result: FAIL", text)
        self.assertIn("https://github.com/CAPHTECH/xiryu", text)

    @requires_cadical
    @requires_kernel
    def test_step_summary_escapes_fences_handles_errors_and_truncates(self):
        native = find_native_xiryu()
        work = self.t / "summary_edge"
        # 1) Directory name containing 4 backticks must get a >=5-backtick fence.
        bt_dir = work / "````inject"
        bt_dir.mkdir(parents=True)
        (bt_dir / "compose.yml").write_text(UNSAFE_COMPOSE)
        summary = self.t / "edge_summary.md"
        base = {"INPUT_XIRYU_PATH": str(native), "INPUT_PACK": "compose", "XIRYU_HOME": str(REPO),
                "GITHUB_STEP_SUMMARY": str(summary), "INPUT_SARIF_FILE": ""}
        p_bt = self.script("run", {**base, "INPUT_TARGETS": "````inject\n"}, cwd=work)
        self.assertEqual(p_bt.returncode, 0, p_bt.stdout + p_bt.stderr)
        self.assertEqual(self.outputs()["exit-code"], "1")
        bt_text = summary.read_text(encoding="utf-8")
        self.assertIn("`````text\n", bt_text)
        self.assertIn("[guard] FAIL ````inject/compose.yml", bt_text)

        # 2) Exit-2 stderr-only error with hostile pack name must sanitize heading & emit fallback line.
        summary.unlink()
        self.gh_out.write_text("")
        p_err = self.script("run", {**base, "INPUT_PACK": "bad`<x>\n## forged", "INPUT_TARGETS": "."}, cwd=work)
        self.assertEqual(p_err.returncode, 0, p_err.stdout + p_err.stderr)
        self.assertEqual(self.outputs()["exit-code"], "2")
        err_text = summary.read_text(encoding="utf-8")
        self.assertIn("— ERROR", err_text)
        self.assertNotIn("\n## forged", err_text)
        self.assertIn("No guard summary lines emitted on stdout", err_text)

        # 3) More than 20 FAIL/hint lines must emit a truncation note.
        many = work / "many"
        many.mkdir()
        for i in range(12):
            sub = many / f"svc{i:02d}"
            sub.mkdir()
            (sub / "compose.yml").write_text(UNSAFE_COMPOSE)
        summary.unlink()
        self.gh_out.write_text("")
        p_many = self.script("run", {**base, "INPUT_TARGETS": "many\n"}, cwd=work)
        self.assertEqual(p_many.returncode, 0, p_many.stdout + p_many.stderr)
        self.assertEqual(self.outputs()["exit-code"], "1")
        many_text = summary.read_text(encoding="utf-8")
        self.assertIn("more finding/hint line(s) truncated", many_text)

    @requires_cadical
    @requires_kernel
    def test_inputs_are_data_not_shell(self):
        native = find_native_xiryu()
        marker = self.t / "PWNED"
        p = self.script("run", {"INPUT_XIRYU_PATH": str(native), "INPUT_PACK": "compose", "XIRYU_HOME": str(REPO),
                                "INPUT_TARGETS": f"$(touch {marker})\n`touch {marker}`", "INPUT_SARIF_FILE": ""}, cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outputs()["exit-code"], "2")
        self.assertIn("target not found: $(touch", p.stderr)
        self.assertFalse(marker.exists())
        for key, val in (("INPUT_STRICT", "yes"), ("INPUT_CHANGED_ONLY", "1")):
            with self.subTest(key=key):
                p = self.script("run", {"INPUT_XIRYU_PATH": str(native), "INPUT_PACK": "compose", key: val}, cwd=self.t)
                self.assertEqual(p.returncode, 2)
                self.assertIn("must be true or false", p.stderr)

    @requires_cadical
    @requires_kernel
    def test_option_like_inputs_are_targets_and_a_non_check_exit_fails(self):
        # Review finding: `targets: --help` printed the help text and exited 0, which the action took as a pass.
        native = find_native_xiryu()
        base = {"INPUT_XIRYU_PATH": str(native), "INPUT_PACK": "compose", "XIRYU_HOME": str(REPO), "INPUT_SARIF_FILE": ""}
        for env, want in (({"INPUT_TARGETS": "--help"}, "target not found: --help"),
                          ({"INPUT_TARGETS": "-v\n--version"}, "target not found: -v"),
                          ({"INPUT_PACK": "--help", "INPUT_TARGETS": "."}, "unknown pack '--help'")):
            with self.subTest(env=env):
                self.gh_out.write_text("")
                p = self.script("run", {**base, **env}, cwd=self.t)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(self.outputs()["exit-code"], "2", p.stdout + p.stderr)
                self.assertIn(want, p.stderr)
                self.assertNotIn("usage:", p.stdout)
        # Any exit 0 that is not a guard verdict (no `[guard] Result: PASS` line) is an error, not a pass.
        fake = self.t / "fake-xiryu"
        fake.write_text("#!/bin/sh\necho 'usage: xiryu guard ...'\nexit 0\n")
        fake.chmod(0o755)
        self.gh_out.write_text("")
        p = self.script("run", {**base, "INPUT_XIRYU_PATH": str(fake), "INPUT_TARGETS": "."}, cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outputs()["exit-code"], "2")
        self.assertIn('without a "[guard] Result: PASS" line', p.stderr)

    @requires_cadical
    @requires_kernel
    @unittest.skipIf(shutil.which("git") is None, "git not installed")
    def test_changed_only_against_a_base_commit(self):
        native = find_native_xiryu()
        work = self.t / "repo"
        (work / "old").mkdir(parents=True)
        (work / "old" / "compose.yml").write_text(UNSAFE_COMPOSE)

        def git(*a):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c",
                                   "commit.gpgsign=false", *a], cwd=str(work), check=True, capture_output=True, text=True)

        git("init", "-q")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        base_sha = git("rev-parse", "HEAD").stdout.strip()
        (work / "new").mkdir()
        (work / "new" / "compose.yml").write_text(SAFE_COMPOSE)
        git("add", ".")
        git("commit", "-q", "-m", "change")
        env = {"INPUT_XIRYU_PATH": str(native), "INPUT_PACK": "compose", "XIRYU_HOME": str(REPO),
               "INPUT_CHANGED_ONLY": "true", "PR_BASE_SHA": base_sha, "INPUT_SARIF_FILE": ""}
        p = self.script("run", env, cwd=work)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outputs()["exit-code"], "0")  # old/compose.yml is unchanged, so not checked
        self.assertIn("1 changed file(s) since", p.stdout)
        self.gh_out.write_text("")
        p = self.script("run", {**env, "PR_BASE_SHA": "0" * 40}, cwd=work)
        self.assertEqual(p.returncode, 2)
        self.assertIn("is not in the checkout", p.stderr)
        p = self.script("run", {**env, "PR_BASE_SHA": ""}, cwd=work)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outputs()["exit-code"], "1")  # no base: everything is checked, never skipped
        self.assertIn("checking every target", p.stdout)


    @requires_cadical
    @requires_kernel
    @unittest.skipIf(shutil.which("git") is None, "git not installed")
    def test_changed_only_sees_deletions_and_unusual_names(self):
        # Review findings: a deleted manifest and a git-quoted name both gave "Nothing to check" -> PASS.
        native = find_native_xiryu()
        work = self.t / "repo"
        (work / "app").mkdir(parents=True)
        (work / "app" / "deploy.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: web, namespace: prod}\nspec:\n  replicas: 2\n"
            "  selector: {matchLabels: {app: web}}\n  template:\n    metadata: {labels: {app: web}}\n"
            "    spec:\n      containers: [{name: web, image: nginx}]\n")
        (work / "app" / "netpol.yaml").write_text(
            "apiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\nmetadata: {name: deny, namespace: prod}\n"
            "spec:\n  podSelector: {}\n  policyTypes: [Ingress]\n")

        def git(*a):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c",
                                   "commit.gpgsign=false", *a], cwd=str(work), check=True, capture_output=True, text=True)

        git("init", "-q")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        base_sha = git("rev-parse", "HEAD").stdout.strip()
        git("rm", "-q", "app/netpol.yaml")
        git("commit", "-q", "-m", "delete the default-deny policy")
        env = {"INPUT_XIRYU_PATH": str(native), "INPUT_PACK": "k8s", "XIRYU_HOME": str(REPO),
               "INPUT_CHANGED_ONLY": "true", "PR_BASE_SHA": base_sha, "INPUT_SARIF_FILE": ""}
        p = self.script("run", env, cwd=work)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outputs()["exit-code"], "1", p.stdout)
        self.assertIn("1 unit(s) selected", p.stdout)
        self.assertIn("k8s.default-deny-ingress", p.stdout)

        base2 = git("rev-parse", "HEAD").stdout.strip()
        odd = work / 'q"x'
        odd.mkdir()
        (odd / "compose.yml").write_text(UNSAFE_COMPOSE)
        git("add", ".")
        git("commit", "-q", "-m", "odd name")
        self.gh_out.write_text("")
        p = self.script("run", {**env, "INPUT_PACK": "compose", "PR_BASE_SHA": base2}, cwd=work)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outputs()["exit-code"], "1", p.stdout)
        self.assertIn('[guard] FAIL q"x/compose.yml', p.stdout)

    @requires_cadical
    @requires_kernel
    def test_include_and_exclude_globs_pass_to_guard(self):
        native = find_native_xiryu()
        sarif = self.t / "pg-include.sarif"
        p = self.script(
            "run",
            {
                "INPUT_XIRYU_PATH": str(native),
                "INPUT_PACK": "postgres",
                "INPUT_TARGETS": str(REPO / "examples/db/sql_pr_safe"),
                "INPUT_INCLUDE": "**/*.sql",
                "INPUT_SARIF_FILE": str(sarif),
                "XIRYU_HOME": str(REPO),
            },
        )
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.outputs()["exit-code"], "0", p.stdout)
        self.assertIn("[guard] Result: PASS", p.stdout)
        self.assertFalse(sarif_problems(json.loads(sarif.read_text(encoding="utf-8"))))

        work = self.t / "inc_exc"
        (work / "custom").mkdir(parents=True)
        (work / "skip").mkdir(parents=True)
        (work / "custom" / "compose.yml").write_text(SAFE_COMPOSE, encoding="utf-8")
        (work / "skip" / "compose.yml").write_text(UNSAFE_COMPOSE, encoding="utf-8")
        self.gh_out.write_text("")
        p_no_exc = self.script(
            "run",
            {
                "INPUT_XIRYU_PATH": str(native),
                "INPUT_PACK": "compose",
                "INPUT_TARGETS": ".",
                "INPUT_INCLUDE": "custom/*.yml\nskip/*.yml\n",
                "INPUT_SARIF_FILE": "",
                "XIRYU_HOME": str(REPO),
            },
            cwd=work,
        )
        self.assertEqual(p_no_exc.returncode, 0, p_no_exc.stdout + p_no_exc.stderr)
        self.assertEqual(self.outputs()["exit-code"], "1", p_no_exc.stdout)

        self.gh_out.write_text("")
        p_exc = self.script(
            "run",
            {
                "INPUT_XIRYU_PATH": str(native),
                "INPUT_PACK": "compose",
                "INPUT_TARGETS": ".",
                "INPUT_INCLUDE": "custom/*.yml\nskip/*.yml\n",
                "INPUT_EXCLUDE": "  \nskip/*.yml\n",
                "INPUT_SARIF_FILE": "",
                "XIRYU_HOME": str(REPO),
            },
            cwd=work,
        )
        self.assertEqual(p_exc.returncode, 0, p_exc.stdout + p_exc.stderr)
        self.assertEqual(self.outputs()["exit-code"], "0", p_exc.stdout)
        self.assertIn("[guard] Result: PASS", p_exc.stdout)

    def test_include_and_exclude_reject_leading_dash_and_shell_metachars(self):
        native = find_native_xiryu()
        marker = self.t / "PWNED"
        for field in ("INPUT_INCLUDE", "INPUT_EXCLUDE"):
            for bad in ("--strict", "-v", "ok/*.sql\n--json"):
                with self.subTest(field=field, bad=bad):
                    p = self.script(
                        "run",
                        {
                            "INPUT_XIRYU_PATH": str(native),
                            "INPUT_PACK": "postgres",
                            "INPUT_TARGETS": str(self.t),
                            field: bad,
                            "INPUT_SARIF_FILE": "",
                        },
                    )
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                    self.assertIn("must not start with '-'", p.stderr)
        p_meta = self.script(
            "run",
            {
                "INPUT_XIRYU_PATH": str(native),
                "INPUT_PACK": "postgres",
                "INPUT_TARGETS": str(self.t),
                "INPUT_INCLUDE": f"$(touch {marker})",
                "INPUT_SARIF_FILE": "",
                "XIRYU_HOME": str(REPO),
            },
        )
        self.assertEqual(p_meta.returncode, 0, p_meta.stdout + p_meta.stderr)
        self.assertEqual(self.outputs()["exit-code"], "2", p_meta.stdout)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
