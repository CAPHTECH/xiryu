"""`xiryu guard` (Issue #25): data-only packs, waivers, narrowing, --from-stdin, SARIF 2.1.0.

Security invariant under test: a pack `.toml` cannot make xiryu start a program, run a shell or Python
code, or read a domain/policy file it names. Malicious packs are rejected (exit 2, fail closed on unknown
keys), a bare pack name never resolves to a file in the working directory, and an audit hook observes
that no process started during a guard run carries any pack-provided text in its argv.

SARIF: the full official JSON schema is not available offline here, so `sarif_problems` checks the
properties the SARIF 2.1.0 schema requires (and the value domains of the ones guard emits) by hand.
"""
from __future__ import annotations

import datetime as dt
import json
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

from helpers import CLI, EXAMPLES, REPO, cadical_path, requires_cadical, requires_kernel

import guard  # noqa: E402  (xiryu-forge is on sys.path via helpers)

FIX = EXAMPLES / "infra" / "fixtures"
SAFE_COMPOSE = "services:\n  web:\n    image: nginx\n    healthcheck:\n      test: [\"CMD\", \"true\"]\n"
UNSAFE_COMPOSE = "services:\n  web:\n    image: nginx\n    ports:\n      - \"80:80\"\n"

VALID_PACK = """\
schema = "xiryu-guard-pack/v1"

[pack]
name = "mini"
description = "test pack"
extractor = "config_policy"
format = "compose"

[target]
include = ["**/*.yml"]

[[check]]
id = "c.public"
property = "forbid_flag"
expr = "has_public_port"
message = "public port"
hint = "bind to loopback"
locate = "ports:"
"""


def run_guard(*args: str, cwd: Path | None = None, stdin: str | None = None, env: dict | None = None,
              timeout: int = 300, native: bool = True) -> subprocess.CompletedProcess:
    from test_cli_coverage import find_native_xiryu

    cli = [str(find_native_xiryu())] if native else [sys.executable, str(CLI)]
    e = dict(os.environ if env is None else env)
    if cadical_path():
        e.setdefault("XIRYU_CADICAL", cadical_path() or "")
    return subprocess.run(
        [*cli, "guard", *args], cwd=str(cwd or REPO), env=e, input=stdin,
        capture_output=True, text=True, encoding="utf-8", timeout=timeout,
    )


# ------------------------------------------------------------------ SARIF 2.1.0 structure check
_LEVELS = {"none", "note", "warning", "error"}
_SUPPRESSION_KINDS = {"inSource", "external"}
_SUPPRESSION_STATUS = {"accepted", "underReview", "rejected"}


def _message_ok(m) -> bool:
    return isinstance(m, dict) and (isinstance(m.get("text"), str) or isinstance(m.get("id"), str))


def sarif_problems(doc) -> list[str]:
    """Problems with `doc` against the properties SARIF 2.1.0 requires (and the domains guard uses)."""
    p: list[str] = []
    if not isinstance(doc, dict):
        return ["root is not an object"]
    if doc.get("version") != "2.1.0":
        p.append("version must be '2.1.0'")
    if "$schema" in doc and not isinstance(doc["$schema"], str):
        p.append("$schema must be a string")
    runs = doc.get("runs")
    if not isinstance(runs, list):
        return p + ["runs must be an array"]
    for ri, run in enumerate(runs):
        w = f"runs[{ri}]"
        driver = (run.get("tool") or {}).get("driver") if isinstance(run, dict) else None
        if not isinstance(driver, dict) or not isinstance(driver.get("name"), str) or not driver["name"]:
            p.append(f"{w}.tool.driver.name is required")
            continue
        rules = driver.get("rules", [])
        if not isinstance(rules, list):
            p.append(f"{w}.tool.driver.rules must be an array")
            rules = []
        ids = []
        for k, r in enumerate(rules):
            if not isinstance(r, dict) or not isinstance(r.get("id"), str):
                p.append(f"{w}.rules[{k}].id is required")
                continue
            ids.append(r["id"])
            for key in ("shortDescription", "fullDescription", "help"):
                if key in r and not _message_ok(r[key]):
                    p.append(f"{w}.rules[{k}].{key} needs text")
            lvl = (r.get("defaultConfiguration") or {}).get("level")
            if lvl is not None and lvl not in _LEVELS:
                p.append(f"{w}.rules[{k}].defaultConfiguration.level {lvl!r}")
        if len(ids) != len(set(ids)):
            p.append(f"{w}: duplicate rule ids")
        for base, val in (run.get("originalUriBaseIds") or {}).items():
            if not isinstance(val, dict) or not str(val.get("uri", "")).endswith("/"):
                p.append(f"{w}.originalUriBaseIds.{base}.uri must end with '/'")
        results = run.get("results", [])
        if not isinstance(results, list):
            p.append(f"{w}.results must be an array")
            results = []
        for k, res in enumerate(results):
            rw = f"{w}.results[{k}]"
            if not isinstance(res, dict) or not _message_ok(res.get("message")):
                p.append(f"{rw}.message (text or id) is required")
                continue
            if res.get("level") is not None and res["level"] not in _LEVELS:
                p.append(f"{rw}.level {res['level']!r}")
            if "ruleIndex" in res:
                ix = res["ruleIndex"]
                if not isinstance(ix, int) or ix < -1 or ix >= len(rules) or rules[ix].get("id") != res.get("ruleId"):
                    p.append(f"{rw}.ruleIndex does not point at rule {res.get('ruleId')!r}")
            for lk, loc in enumerate(res.get("locations", [])):
                pl = loc.get("physicalLocation") if isinstance(loc, dict) else None
                art = (pl or {}).get("artifactLocation")
                uri = (art or {}).get("uri")
                if not isinstance(uri, str) or not uri or re.search(r"[\s\\]", uri):
                    p.append(f"{rw}.locations[{lk}] artifactLocation.uri {uri!r} is not a URI reference")
                reg = (pl or {}).get("region")
                if reg is not None and (not isinstance(reg.get("startLine"), int) or reg["startLine"] < 1):
                    p.append(f"{rw}.locations[{lk}].region.startLine must be an integer >= 1")
            for sk, s in enumerate(res.get("suppressions", [])):
                if not isinstance(s, dict) or s.get("kind") not in _SUPPRESSION_KINDS:
                    p.append(f"{rw}.suppressions[{sk}].kind is required (inSource/external)")
                elif "status" in s and s["status"] not in _SUPPRESSION_STATUS:
                    p.append(f"{rw}.suppressions[{sk}].status {s['status']!r}")
            for key, val in (res.get("partialFingerprints") or {}).items():
                if not isinstance(val, str):
                    p.append(f"{rw}.partialFingerprints.{key} must be a string")
        for ik, inv in enumerate(run.get("invocations", [])):
            if not isinstance(inv, dict) or not isinstance(inv.get("executionSuccessful"), bool):
                p.append(f"{w}.invocations[{ik}].executionSuccessful (boolean) is required")
                continue
            for nk, n in enumerate(inv.get("toolExecutionNotifications", [])):
                if not _message_ok(n.get("message") if isinstance(n, dict) else None):
                    p.append(f"{w}.invocations[{ik}].toolExecutionNotifications[{nk}].message is required")
    return p


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.t = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def write(self, rel: str, text: str) -> Path:
        p = self.t / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p


# ------------------------------------------------------------------ pack validation (no solver needed)
class PackSecurityTest(_Tmp):
    """Malicious or sloppy packs are refused before anything runs (exit 2, nothing executed)."""

    MALICIOUS = {
        "top-level command": ('command = "touch {m}"\n', "unknown key"),
        "pack run": ('[pack] run =', None),
        "extractor shell": ('extractor = "sh -c \'touch {m}\'"', "extractor: must be one of"),
        "extractor python": ('extractor = "python3"', "extractor: must be one of"),
        "extractor path": ('extractor = "./evil.py"', "extractor: must be one of"),
        "format substitution": ('format = "$(touch {m})"', "format: must be one of"),
        "check exec": ('exec = "touch {m}"', "unknown key"),
        "expr newline": ('expr = """has_public_port\ninclude /etc/passwd"""', "non-printable"),
        "expr comment": ('expr = "has_public_port # x"', "invalid value"),
        "expr quote": ("expr = 'has_public_port and \"x\"'", "invalid value"),
        "expr stray braces": ('expr = "{x}"', "braces are only allowed"),
        "expr when clause": ('expr = "has_public_port when false"', "`when` clause is not allowed"),
        "domain key": ('domain = "../../evil"', "unknown key"),
        "policy file key": ('policy = "/etc/passwd"', "unknown key"),
        "ignore modeled kind": ('ignore_kinds = ["Deployment"]', "cannot be ignored"),
        "skip_unmodeled on compose": ('skip_unmodeled_kinds = true', "only applies to format 'k8s', 'k8s_rbac' or 'auto'"),
        "skip_unmodeled non-bool": ('skip_unmodeled_kinds = "yes"', "expected true or false"),
        "sql key on config pack": ('releases = "releases.toml"', "do not apply"),
        "wrong schema": ('schema = "xiryu-guard-pack/v2"', "schema must be"),
    }

    def _pack(self, case: str, marker: str) -> str:
        frag, _ = self.MALICIOUS[case]
        frag = frag.replace("{m}", marker)
        base = VALID_PACK
        if case == "top-level command":
            return frag + base
        if case == "pack run":
            return base.replace('description = "test pack"\n', f'description = "test pack"\nrun = "touch {marker}"\n')
        if case.startswith("extractor"):
            return base.replace('extractor = "config_policy"', frag)
        if case == "format substitution":
            return base.replace('format = "compose"', frag)
        if case in ("check exec", "expr newline", "expr comment", "expr quote", "expr stray braces", "expr when clause"):
            if case == "check exec":
                return base + frag + "\n"
            return base.replace('expr = "has_public_port"', frag)
        if case in ("domain key", "policy file key", "ignore modeled kind", "skip_unmodeled on compose", "skip_unmodeled non-bool", "sql key on config pack"):
            return base.replace('format = "compose"\n', f'format = "compose"\n{frag}\n')
        if case == "wrong schema":
            return base.replace('schema = "xiryu-guard-pack/v1"', frag)
        raise AssertionError(case)

    def test_malicious_packs_are_rejected_and_run_nothing(self):
        self.write("app/compose.yml", UNSAFE_COMPOSE)
        for case, (_frag, want) in self.MALICIOUS.items():
            with self.subTest(case=case):
                marker = self.t / f"PWNED_{re.sub(r'[^A-Za-z]', '_', case)}"
                pack = self.write(f"packs/{re.sub(r'[^A-Za-z]', '_', case)}.toml", self._pack(case, str(marker)))
                p = run_guard(str(pack), "app", cwd=self.t)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("[xiryu] ERROR: pack ", p.stderr)
                if want:
                    self.assertIn(want, p.stderr)
                self.assertNotIn("[guard] Result", p.stdout)
                self.assertFalse(marker.exists(), f"{case}: marker created")

    def test_unknown_keys_fail_closed_at_every_level(self):
        for where, edit in (
            ("top", lambda s: "extra = 1\n" + s),
            ("[pack]", lambda s: s.replace('format = "compose"\n', 'format = "compose"\nextractor_path = "x"\n')),
            ("[target]", lambda s: s.replace('include = ["**/*.yml"]', 'include = ["**/*.yml"]\nfollow_symlinks = true')),
            ("[[check]]", lambda s: s + 'script = "x"\n'),
        ):
            with self.subTest(where=where):
                with self.assertRaisesRegex(guard.GuardError, "unknown key"):
                    guard.parse_pack(__import__("tomllib").loads(edit(VALID_PACK)), "t")

    def test_sql_pack_fields_are_closed(self):
        sql = textwrap.dedent("""\
            schema = "xiryu-guard-pack/v1"
            [pack]
            name = "s"
            extractor = "sql_migration"
            {extra}
            [target]
            include = ["**/*.sql"]
            [[check]]
            id = "lock"
            property = "{prop}"
            message = "m"
            hint = "h"
            {check_extra}
            """)
        import tomllib

        ok = guard.parse_pack(tomllib.loads(sql.format(extra="", prop="zero_downtime_lock", check_extra="")), "t")
        self.assertEqual(ok.unit, "directory")
        for extra, prop, check_extra, want in (
            ('releases = "../../etc/passwd"', "zero_downtime_lock", "", "invalid value"),
            ('releases = "/abs/releases.toml"', "zero_downtime_lock", "", "invalid value"),
            ('releases = "releases.py"', "zero_downtime_lock", "", "invalid value"),
            ('dialect = "oracle"', "zero_downtime_lock", "", "must be one of"),
            ('format = "k8s"', "zero_downtime_lock", "", "do not apply"),
            ("", "drop_database", "", "must be one of"),
            ("", "zero_downtime_lock", 'expr = "x"', "do not apply"),
        ):
            with self.subTest(extra=extra, prop=prop, check_extra=check_extra):
                with self.assertRaisesRegex(guard.GuardError, want):
                    guard.parse_pack(tomllib.loads(sql.format(extra=extra, prop=prop, check_extra=check_extra)), "t")

    def test_bare_name_never_reads_the_working_directory(self):
        # A file or directory named like a built-in pack in the cwd does not shadow it.
        self.write("k8s", 'schema = "xiryu-guard-pack/v1"\ncommand = "touch PWNED"\n')
        self.write("compose", "garbage")
        cwd = os.getcwd()
        os.chdir(self.t)
        try:
            self.assertEqual(guard.load_pack("k8s").source, "builtin:k8s")
            self.assertEqual(guard.load_pack("compose").source, "builtin:compose")
            with self.assertRaisesRegex(guard.GuardError, "unknown pack"):
                guard.load_pack("nonexistent")
            # The same text given explicitly as a path is read, and refused by validation.
            (self.t / "k8s.toml").write_text((self.t / "k8s").read_text())
            with self.assertRaisesRegex(guard.GuardError, "unknown key"):
                guard.load_pack("k8s.toml")
        finally:
            os.chdir(cwd)

    def test_builtin_packs_parse_and_match_the_extractors(self):
        import config_extract
        import sql_extract
        import tomllib

        self.assertEqual(guard.builtin_pack_names(), ["aws_iam", "compose", "k8s", "k8s_rbac", "mysql", "openapi", "postgres", "terraform"])
        tmpl = tomllib.loads((REPO / "xiryu-forge" / "declarative_templates" / "config_policy.toml").read_text())
        self.assertEqual(set(guard.CONFIG_PROPERTIES), set(tmpl["properties"]))
        self.assertEqual(guard.SQL_POLICIES, sql_extract.SUPPORTED_POLICIES)
        for name in guard.builtin_pack_names():
            with self.subTest(pack=name):
                pk = guard.load_pack(name)
                self.assertEqual(pk.name, name)
                self.assertTrue(set(pk.ignore_kinds) <= set(config_extract.SAFE_IGNORABLE_K8S_KINDS))
                self.assertTrue(all(c.hint and c.message for c in pk.checks))
        self.assertEqual({c.property for c in guard.load_pack("postgres").checks}, set(sql_extract.SUPPORTED_POLICIES))

    def test_guard_module_starts_no_process_itself(self):
        src = (REPO / "xiryu-forge" / "guard.py").read_text(encoding="utf-8")
        for banned in ("subprocess", "os.system", "os.popen", "os.exec", "os.spawn", "eval(", "exec(",
                       "importlib", "__import__", "runpy", "shell=True"):
            self.assertNotIn(banned, src, banned)


@requires_cadical
@requires_kernel
class PackDataNeverReachesAProcessTest(_Tmp):
    """Audit hook over a whole guard run: started processes are the verification tools only, and no argv
    contains text from the pack (description, message, hint, locate, check id)."""

    HOOK = textwrap.dedent("""\
        import json, os, runpy, sys
        log = []
        def hook(event, args):
            if event in ("subprocess.Popen", "os.exec", "os.posix_spawn", "os.spawn", "os.system", "os.startfile"):
                try:
                    exe, argv = args[0], args[1] if len(args) > 1 else None
                    log.append([event, os.fsdecode(exe) if isinstance(exe, (str, bytes, os.PathLike)) else repr(exe),
                                [os.fsdecode(a) if isinstance(a, (str, bytes, os.PathLike)) else repr(a) for a in (argv or [])]
                                if isinstance(argv, (list, tuple)) else repr(argv)])
                except Exception as e:  # never break the run
                    log.append([event, "?", repr(e)])
        sys.addaudithook(hook)
        out = sys.argv.pop(1)
        sys.argv = [sys.argv[1]] + sys.argv[2:]
        try:
            runpy.run_path(sys.argv[0], run_name="__main__")
        except SystemExit as e:
            code = e.code
        else:
            code = 0
        with open(out, "w") as fh:
            json.dump({"code": code, "log": log}, fh)
        """)

    def _audit(self, pack_path: Path, target: str) -> dict:
        hook = self.write("hook.py", self.HOOK)
        out = self.t / "audit.json"
        env = dict(os.environ, PYTHONHASHSEED="0", XIRYU_CADICAL=cadical_path() or "")
        p = subprocess.run([sys.executable, str(hook), str(out), str(CLI), "guard", str(pack_path), target],
                           cwd=str(self.t), env=env, capture_output=True, text=True, timeout=600)
        self.assertTrue(out.is_file(), p.stdout + p.stderr)
        return json.loads(out.read_text())

    def test_pack_text_never_in_argv(self):
        marker = "ZZMARKERZZ"
        pack = VALID_PACK.replace('description = "test pack"', f'description = "{marker} $(touch {marker})"')
        pack = pack.replace('message = "public port"', f'message = "{marker}; rm -rf /"')
        pack = pack.replace('hint = "bind to loopback"', f'hint = "`{marker}`"')
        pack = pack.replace('locate = "ports:"', f'locate = "{marker}"').replace('id = "c.public"', f'id = "{marker}"')
        self.write("app/compose.yml", UNSAFE_COMPOSE)
        pp = self.write("pack.toml", pack)
        res = self._audit(pp, "app")
        self.assertEqual(res["code"], 1, res)
        allowed = {"cadical", "xiryu-kernel", "xiryu-forge", "xiryu-forge.exe", "cadical.exe", "xiryu-kernel.exe"}
        for event, exe, argv in res["log"]:
            blob = json.dumps([exe, argv])
            self.assertNotIn(marker, blob, (event, exe, argv))
            base = Path(exe).name
            self.assertTrue(base in allowed or base.startswith("python") or exe == sys.executable, (event, exe, argv))


# ------------------------------------------------------------------ end-to-end behaviour
@requires_cadical
@requires_kernel
class GuardVerdictTest(_Tmp):
    def test_compose_safe_unsafe_and_hint(self):
        self.write("safe/compose.yml", SAFE_COMPOSE)
        p = run_guard("compose", "safe", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("[guard] Result: PASS", p.stdout)
        self.assertIn("[xiryu] Scope: guard pack compose", p.stdout)
        self.write("bad/compose.yml", UNSAFE_COMPOSE)
        p = run_guard("compose", "bad", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[guard] FAIL bad/compose.yml: compose.no-public-port:", p.stdout)
        self.assertIn("[guard] FAIL bad/compose.yml: compose.healthcheck [svc_web_healthcheck]:", p.stdout)
        self.assertIn("[guard]   hint: bind it to loopback", p.stdout)
        self.assertIn("[guard] Result: FAIL", p.stdout)

    def test_terraform_and_k8s_fixtures(self):
        shutil.copy(FIX / "tf_plan_safe.json", self.write("tf/safe.json", ""))
        p = run_guard("terraform", "tf", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        shutil.copy(FIX / "tf_plan_split_sg.json", self.write("tf/split.json", ""))
        p = run_guard("terraform", "tf", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("[guard] FAIL tf/split.json: tf.no-public-db:", p.stdout)
        shutil.copy(FIX / "k8s_deploy_safe.yml", self.write("k/safe/app.yml", ""))
        shutil.copy(FIX / "k8s_deploy_unsafe.yml", self.write("k/unsafe/app.yml", ""))
        p = run_guard("k8s", "k", "-v", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("[guard] ok k/safe: 5 check(s) VERIFIED", p.stdout)
        self.assertIn("[guard] FAIL k/unsafe: k8s.pdb [cfg_web_api_has_pdb]:", p.stdout)
        self.assertIn("[guard] FAIL k/unsafe: k8s.rolling-update-pdb [cfg_web_api_rollout_safe]:", p.stdout)

    def test_k8s_unit_is_a_directory_across_files(self):
        # Deployment and its PDB / default-deny NetworkPolicy in separate files of one directory: no finding.
        text = (FIX / "k8s_deploy_safe.yml").read_text()
        docs = [d for d in text.split("\n---\n") if d.strip()]
        self.assertGreaterEqual(len(docs), 2)
        for i, d in enumerate(docs):
            self.write(f"app/{i:02d}.yaml", d.strip() + "\n")
        p = run_guard("k8s", "app", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_unmodeled_input_is_an_error_with_a_hint_never_a_pass(self):
        # An unmodeled-only k8s directory still fails closed with exit 2 (nothing checked)
        # while explicitly naming the skipped unmodeled kind in notes / Scope / unmodeled.
        self.write("ds/daemonset.yaml", "apiVersion: apps/v1\nkind: DaemonSet\nmetadata:\n  name: agent\nspec:\n  selector: {}\n")
        p = run_guard("k8s", "ds", cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("NOTE ds: skipped 1 unmodeled Kubernetes resource(s) (not checked): DaemonSet: 1", p.stdout)
        self.assertIn("unmodeled resources skipped (not checked): 1 resource(s) (DaemonSet: 1)", p.stdout)
        self.assertIn("[guard] ERROR nothing was checked", p.stdout)
        self.assertIn("[guard] Result: ERROR", p.stdout)
        # A custom pack with default skip_unmodeled_kinds = false still refuses DaemonSet at extraction.
        strict_pack = self.write("strict_k8s.toml", textwrap.dedent("""\
            schema = "xiryu-guard-pack/v1"
            [pack]
            name = "strict-k8s"
            extractor = "config_policy"
            format = "k8s"
            unit = "directory"
            [target]
            include = ["**/*.yaml"]
            [[check]]
            id = "k8s.no-nodeport"
            property = "forbid_flag"
            expr = "has_nodeport"
            message = "NodePort"
            hint = "use ClusterIP"
            """))
        p = run_guard(str(strict_pack), "ds", cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("[guard] ERROR ds: extract: ds/daemonset.yaml: unsupported Kubernetes kind 'DaemonSet'", p.stdout)
        self.assertIn("[guard]   hint: the extractor does not model this kind", p.stdout)
        self.assertIn("[guard] Result: ERROR", p.stdout)
        # An ERROR unit next to a VIOLATION unit: the run is an ERROR (maximum), not a FAIL or a PASS.
        self.write("bad/compose.yml", UNSAFE_COMPOSE)
        self.write("broken/compose.yml", "services: [\n")
        p = run_guard("compose", ".", cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("[guard] FAIL bad/compose.yml", p.stdout)
        self.assertIn("[guard] ERROR broken/compose.yml: extract:", p.stdout)

    def test_k8s_unmodeled_kinds_mixed_directory_reports_explicitly(self):
        # Mixed directory with Deployment + Service + PDB + NetPol AND unmodeled workload/auxiliary/CRD kinds.
        shutil.copy(FIX / "k8s_deploy_safe.yml", self.write("app/a-app.yml", ""))
        self.write("app/b-aux.yaml", textwrap.dedent("""\
            apiVersion: apps/v1
            kind: DaemonSet
            metadata: {name: node-agent}
            spec: {selector: {matchLabels: {app: agent}}, template: {metadata: {labels: {app: agent}}, spec: {containers: [{name: a, image: img}]}}}
            ---
            apiVersion: batch/v1
            kind: Job
            metadata: {name: migrate}
            ---
            apiVersion: batch/v1
            kind: CronJob
            metadata: {name: nightly}
            ---
            apiVersion: v1
            kind: Pod
            metadata: {name: debug}
            ---
            apiVersion: autoscaling/v2
            kind: HorizontalPodAutoscaler
            metadata: {name: web-hpa}
            ---
            apiVersion: networking.istio.io/v1
            kind: Gateway
            metadata: {name: edge-gw}
            ---
            apiVersion: argoproj.io/v1alpha1
            kind: Application
            metadata: {name: web-argo}
            """))
        # Unmodeled-only sibling directory must be NOT_APPLICABLE instead of crashing the whole run.
        self.write("jobs/cron.yaml", "apiVersion: batch/v1\nkind: CronJob\nmetadata:\n  name: cleanup\n")
        p = run_guard("k8s", "app", "jobs", "--json", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(doc["result"], "PASS")
        self.assertEqual({u["unit"]: u["outcome"] for u in doc["units"]}, {"app": "verdict", "jobs": "not_applicable"})
        for want in (
            "Application: 1", "CronJob: 2", "DaemonSet: 1",
            "Gateway: 1", "HorizontalPodAutoscaler: 1", "Job: 1", "Pod: 1",
        ):
            self.assertIn(want, doc["scope"])
            self.assertIn(want, doc["unmodeled"])
        self.assertTrue(any("NOTE app:" in n for n in doc["notes"]))
        self.assertTrue(any("NOTE jobs:" in n for n in doc["notes"]))

        # Casing spoof of a security-modeled kind must still fail closed.
        self.write("spoof/bad.yaml", "apiVersion: apps/v1\nkind: deployment\nmetadata:\n  name: web\n")
        p = run_guard("k8s", "spoof", cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("unsupported Kubernetes kind 'deployment'", p.stdout)

        # Spoofed apiVersion on an allowlisted passive kind must still fail closed.
        self.write("cm_spoof/cm.yaml", "apiVersion: evil.io/v1\nkind: ConfigMap\nmetadata:\n  name: fake\n")
        p = run_guard("k8s", "cm_spoof", cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("evil.io/v1", p.stdout)

    def test_k8s_multi_resource_interactions(self):
        # 1. PDB drain deadlock (minAvailable == replicas) and maxUnavailable: 0
        self.write("deadlock_min/app.yaml", textwrap.dedent("""\
            apiVersion: apps/v1
            kind: Deployment
            metadata: {name: web, namespace: prod}
            spec:
              replicas: 2
              selector: {matchLabels: {app: web}}
              template: {metadata: {labels: {app: web}}, spec: {containers: [{name: w, image: nginx}]}}
            ---
            apiVersion: policy/v1
            kind: PodDisruptionBudget
            metadata: {name: web-pdb, namespace: prod}
            spec: {minAvailable: 2, selector: {matchLabels: {app: web}}}
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata: {name: deny, namespace: prod}
            spec: {podSelector: {}, policyTypes: [Ingress], ingress: []}
            """))
        p = run_guard("k8s", "deadlock_min", "--json", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        st = {r["check"]: r["status"] for r in json.loads(p.stdout)["results"]}
        self.assertEqual(st["k8s.pdb-allows-disruption"], "VIOLATION")

        self.write("deadlock_zero/app.yaml", textwrap.dedent("""\
            apiVersion: apps/v1
            kind: Deployment
            metadata: {name: web, namespace: prod}
            spec:
              replicas: 3
              selector: {matchLabels: {app: web}}
              template: {metadata: {labels: {app: web}}, spec: {containers: [{name: w, image: nginx}]}}
            ---
            apiVersion: policy/v1
            kind: PodDisruptionBudget
            metadata: {name: web-pdb, namespace: prod}
            spec: {maxUnavailable: 0, selector: {matchLabels: {app: web}}}
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata: {name: deny, namespace: prod}
            spec: {podSelector: {}, policyTypes: [Ingress], ingress: []}
            """))
        p = run_guard("k8s", "deadlock_zero", "--json", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        st = {r["check"]: r["status"] for r in json.loads(p.stdout)["results"]}
        self.assertEqual(st["k8s.pdb-allows-disruption"], "VIOLATION")

        # 2. RollingUpdate drops below PDB minAvailable & Recreate strategy
        self.write("rollout_conflict/app.yaml", textwrap.dedent("""\
            apiVersion: apps/v1
            kind: Deployment
            metadata: {name: web, namespace: prod}
            spec:
              replicas: 3
              strategy: {type: RollingUpdate, rollingUpdate: {maxUnavailable: 2}}
              selector: {matchLabels: {app: web}}
              template: {metadata: {labels: {app: web}}, spec: {containers: [{name: w, image: nginx}]}}
            ---
            apiVersion: policy/v1
            kind: PodDisruptionBudget
            metadata: {name: web-pdb, namespace: prod}
            spec: {minAvailable: 2, selector: {matchLabels: {app: web}}}
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata: {name: deny, namespace: prod}
            spec: {podSelector: {}, policyTypes: [Ingress], ingress: []}
            """))
        p = run_guard("k8s", "rollout_conflict", "--json", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        st = {r["check"]: r["status"] for r in json.loads(p.stdout)["results"]}
        self.assertEqual(st["k8s.rolling-update-pdb"], "VIOLATION")
        self.assertEqual(st["k8s.pdb-allows-disruption"], "VERIFIED")

        # 3. Ingress -> missing Service or cross-namespace mismatch or wrong port name
        self.write("ing_missing/app.yaml", textwrap.dedent("""\
            apiVersion: networking.k8s.io/v1
            kind: Ingress
            metadata: {name: edge, namespace: prod}
            spec:
              rules:
                - http:
                    paths:
                      - path: /
                        pathType: Prefix
                        backend: {service: {name: api, port: {number: 80}}}
            ---
            apiVersion: v1
            kind: Service
            metadata: {name: api, namespace: other}
            spec: {type: ClusterIP, ports: [{port: 80}]}
            """))
        p = run_guard("k8s", "ing_missing", "--json", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        st = {r["check"]: r["status"] for r in json.loads(p.stdout)["results"]}
        self.assertEqual(st["k8s.ingress-service-backend"], "VIOLATION")

        self.write("ing_port_name/app.yaml", textwrap.dedent("""\
            apiVersion: networking.k8s.io/v1
            kind: Ingress
            metadata: {name: edge, namespace: prod}
            spec:
              rules:
                - http:
                    paths:
                      - path: /
                        pathType: Prefix
                        backend: {service: {name: api, port: {name: http}}}
            ---
            apiVersion: v1
            kind: Service
            metadata: {name: api, namespace: prod}
            spec: {type: ClusterIP, ports: [{name: http, port: 80}]}
            """))
        p = run_guard("k8s", "ing_port_name", "--json", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        st = {r["check"]: r["status"] for r in json.loads(p.stdout)["results"]}
        self.assertEqual(st["k8s.ingress-service-backend"], "VERIFIED")

        # 4. LoadBalancer Service + default-deny NetworkPolicy with no allow policy
        self.write("lb_blocked/app.yaml", textwrap.dedent("""\
            apiVersion: apps/v1
            kind: Deployment
            metadata: {name: web, namespace: prod}
            spec:
              replicas: 3
              selector: {matchLabels: {app: web}}
              template: {metadata: {labels: {app: web}}, spec: {containers: [{name: w, image: nginx}]}}
            ---
            apiVersion: v1
            kind: Service
            metadata: {name: web, namespace: prod}
            spec: {type: LoadBalancer, selector: {app: web}, ports: [{port: 80}]}
            ---
            apiVersion: policy/v1
            kind: PodDisruptionBudget
            metadata: {name: web-pdb, namespace: prod}
            spec: {minAvailable: 2, selector: {matchLabels: {app: web}}}
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata: {name: deny, namespace: prod}
            spec: {podSelector: {}, policyTypes: [Ingress], ingress: []}
            """))
        p = run_guard("k8s", "lb_blocked", "--json", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        st = {r["check"]: r["status"] for r in json.loads(p.stdout)["results"]}
        self.assertEqual(st["k8s.default-deny-ingress"], "VERIFIED")
        self.assertEqual(st["k8s.exposed-netpol-allow"], "VIOLATION")

        # Adding an allow policy for app=web fixes k8s.exposed-netpol-allow.
        self.write("lb_blocked/allow.yaml", textwrap.dedent("""\
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata: {name: allow-web, namespace: prod}
            spec:
              podSelector: {matchLabels: {app: web}}
              policyTypes: [Ingress]
              ingress: [{from: [{namespaceSelector: {matchLabels: {env: edge}}}]}]
            """))
        p = run_guard("k8s", "lb_blocked", "--json", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        st = {r["check"]: r["status"] for r in json.loads(p.stdout)["results"]}
        self.assertEqual(st["k8s.exposed-netpol-allow"], "VERIFIED")

    def test_helm_charts_and_symlinks_are_skipped_visibly(self):
        self.write("chart/Chart.yaml", "apiVersion: v2\nname: c\nversion: 0.1.0\n")
        self.write("chart/templates/svc.yaml", "apiVersion: v1\nkind: Service\nmetadata:\n  name: {{ .Release.Name }}\n")
        shutil.copy(FIX / "k8s_deploy_safe.yml", self.write("plain/app.yml", ""))
        if hasattr(os, "symlink"):
            try:
                os.symlink(FIX / "k8s_deploy_unsafe.yml", self.t / "plain" / "link.yml")
            except OSError:
                pass
        p = run_guard("k8s", ".", cwd=self.t)
        # A selected file that was not read is not a pass (review finding: Chart.yaml / symlink -> silent PASS).
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("[guard] ERROR chart/templates/svc.yaml: skipped: not checked: Helm chart", p.stdout)
        excl = ["--exclude", "chart/**"]
        if (self.t / "plain" / "link.yml").is_symlink():
            self.assertIn("[guard] ERROR plain/link.yml: skipped: not checked: symbolic link (not followed)", p.stdout)
            excl += ["--exclude", "plain/link.yml"]
        p = run_guard("k8s", ".", *excl, cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        # The same under --changed-files: touching a Chart.yaml next to a changed manifest does not hide it.
        self.write("plain/Chart.yaml", "apiVersion: v2\nname: c\nversion: 0.1.0\n")
        ch = self.write("changed.txt", "plain/app.yml\nplain/Chart.yaml\n")
        p = run_guard("k8s", ".", "--exclude", "chart/**", "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("[guard] ERROR plain/app.yml: skipped: not checked: Helm chart", p.stdout)
        self.assertNotIn("Nothing to check", p.stdout)

    def test_sql_pack_on_shipped_pr_examples(self):
        p = run_guard("postgres", "examples/db/sql_pr_unsafe", "examples/db/sql_pr_safe", "--include", "**/*.sql", timeout=900)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[guard] FAIL examples/db/sql_pr_unsafe: sql.zero-downtime-lock:", p.stdout)
        self.assertNotIn("FAIL examples/db/sql_pr_safe", p.stdout)

    def test_sql_model_limits_give_a_cause_and_next_action(self):
        # Cross-file table reference and the 4-table cap: fail closed (exit 2) with a one-line hint.
        self.write("m1/002_alter.sql", "ALTER TABLE users ADD COLUMN nick TEXT;\n")
        self.write("m1/002_alter.down.sql", "DROP TABLE users;\n")  # down migrations are excluded
        tables = "".join(f"CREATE TABLE t{i} (id INT PRIMARY KEY);\n" for i in range(5))
        self.write("m2/001_init.sql", tables + "CREATE INDEX CONCURRENTLY i0 ON t0 (id);\n")
        p = run_guard("postgres", ".", "--include", "m*/*.sql", cwd=self.t, timeout=900)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("1 file(s) excluded", p.stdout)
        self.assertIn("[guard] ERROR m1: extract:", p.stdout)
        self.assertIn("undeclared table 'users'", p.stdout)
        self.assertIn("[guard]   hint: declare the table in the releases manifest (`tables`)", p.stdout)
        self.assertIn("[guard] ERROR m2: extract:", p.stdout)
        self.assertIn("[guard]   hint: the sql_migration model is bounded", p.stdout)
        # Review finding: the hint suggested --changed-files, which selects whole directory units and cannot shrink
        # them; --include does (a directory unit holds only the selected files).
        hint = next(ln for ln in p.stdout.splitlines() if "hint: the sql_migration model is bounded" in ln)
        self.assertIn("--include", hint)
        self.assertNotIn("--changed-files", hint)
        p = run_guard("postgres", ".", "--include", "m2/*.sql", "--checks", "sql.zero-downtime-lock", cwd=self.t, timeout=900)
        self.assertIn("exceeding sql_migration limit", p.stdout)


@requires_cadical
@requires_kernel
class CorpusRegressionTest(_Tmp):
    """Edge cases found by running guard on real repositories (docs/guard-corpus.md); every input here is a
    minimal synthesized reproduction, not a copy of third-party files."""

    def test_passive_kinds_only_directory_is_not_applicable(self):
        # Seen in argocd-example-apps: a directory holding only a ConfigMap made the run an ERROR.
        self.write("cm/config.yaml", "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c\ndata:\n  a: b\n")
        shutil.copy(FIX / "k8s_deploy_safe.yml", self.write("app/app.yml", ""))
        p = run_guard("k8s", ".", "-v", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("[guard] n/a cm: *: Kubernetes config contains no modeled resources after ignoring kinds: ConfigMap", p.stdout)

    def test_nothing_checked_is_not_a_pass(self):
        self.write("cm/config.yaml", "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c\n")
        self.write("values.yaml", "replicaCount: 1\n")
        p = run_guard("k8s", ".", cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("[guard] ERROR nothing was checked", p.stdout)
        ch = self.write("changed.txt", "values.yaml\n")
        p = run_guard("k8s", ".", "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_directory_unit_error_names_the_file(self):
        # Seen in microservices-demo / istio samples: "unsupported kind" for a directory without the file name.
        # Built-in k8s pack skips CRDs cleanly with explicit unmodeled reporting; a strict pack (default
        # skip_unmodeled_kinds = false) still fails closed and names the offending file.
        shutil.copy(FIX / "k8s_deploy_safe.yml", self.write("app/a-app.yml", ""))
        self.write("app/b-entry.yaml", "apiVersion: networking.istio.io/v1\nkind: ServiceEntry\nmetadata:\n  name: e\n")
        p = run_guard("k8s", ".", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("NOTE app: skipped 1 unmodeled Kubernetes resource(s) (not checked): ServiceEntry: 1", p.stdout)
        self.assertIn("unmodeled resources skipped (not checked): 1 resource(s) (ServiceEntry: 1)", p.stdout)
        strict_pack = self.write("strict_k8s.toml", textwrap.dedent("""\
            schema = "xiryu-guard-pack/v1"
            [pack]
            name = "strict-k8s"
            extractor = "config_policy"
            format = "k8s"
            unit = "directory"
            [target]
            include = ["**/*.yaml", "**/*.yml"]
            [[check]]
            id = "k8s.no-nodeport"
            property = "forbid_flag"
            expr = "has_nodeport"
            message = "NodePort"
            hint = "use ClusterIP"
            """))
        p = run_guard(str(strict_pack), "app", cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("[guard] ERROR app: extract: app/b-entry.yaml: unsupported Kubernetes kind 'ServiceEntry'", p.stdout)

    def test_tool_config_files_are_not_manifests(self):
        # Seen in microservices-demo (skaffold `kind: Config`) and example-voting-app (`.vscode/launch.json` JSONC).
        shutil.copy(FIX / "k8s_deploy_safe.yml", self.write("app/app.yml", ""))
        self.write("skaffold.yaml", "apiVersion: skaffold/v4beta1\nkind: Config\n")
        self.write("app/kustomization.yaml", "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n")
        self.write(".vscode/launch.json", "{\n  // comment\n  \"version\": \"0.2.0\"\n}\n")
        p = run_guard("k8s", ".", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("2 file(s) excluded", p.stdout)

    def test_utf16_plan_and_plan_without_resources(self):
        # Seen in checkov test plans: UTF-16 (BOM) plan JSON from PowerShell, and plans with no managed resources.
        self.t.joinpath("tf").mkdir()
        (self.t / "tf" / "win.json").write_bytes((FIX / "tf_plan_unsafe.json").read_text().encode("utf-16"))
        empty = {"format_version": "1.2", "terraform_version": "1.6.0",
                 "planned_values": {"root_module": {"resources": [{"address": "data.aws_ami.x", "mode": "data",
                                                                   "type": "aws_ami", "name": "x", "values": {}}]}}}
        self.write("tf/empty.json", json.dumps(empty))
        p = run_guard("terraform", "tf", "-v", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[guard] FAIL tf/win.json: tf.no-public-db:", p.stdout)
        self.assertIn("[guard] n/a tf/empty.json: *: Terraform plan contains no managed resources", p.stdout)

    def test_mysql_concurrently_rejected_at_extraction(self):
        self.write("migrations/001_init.sql", "CREATE TABLE a (id INT PRIMARY KEY, x TEXT);\n")
        self.write("migrations/002_idx.sql", "CREATE INDEX CONCURRENTLY i_x ON a (x);\n")
        p = run_guard("mysql", ".", cwd=self.t, timeout=900)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("[guard] ERROR migrations: extract:", p.stdout)
        self.assertIn("CONCURRENTLY is only supported in PostgreSQL", p.stdout)
        self.assertNotIn("xiryu-guard-", p.stdout)

    def test_checker_refusal_names_no_temporary_path(self):
        # Supply a malformed generated spec so the checker still exercises path scrubbing
        # now that the extractor itself rejects PostgreSQL CONCURRENTLY under MySQL.
        self.write("migrations/001_init.sql", "CREATE TABLE a (id INT PRIMARY KEY, x TEXT);\n")
        code = (
            "import runpy, sys\n"
            f"sys.path.insert(0, {str(REPO / 'xiryu-forge')!r})\n"
            "import sql_extract\n"
            "sql_extract.extract_sql_migration = lambda *a, **kw: 'invalid sqlm'\n"
            f"runpy.run_path({str(CLI)!r}, run_name='__main__')\n"
        )
        p = subprocess.run(
            [sys.executable, "-c", code, "guard", "mysql", "."], cwd=self.t, timeout=900,
            env=dict(os.environ, PYTHONHASHSEED="0", XIRYU_CADICAL=cadical_path() or ""),
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("[guard] SPEC ERROR migrations: sql.zero-downtime-lock: <generated spec>:", p.stdout)
        self.assertNotIn("xiryu-guard-", p.stdout)

    def test_sql_pack_defaults_to_migration_directories(self):
        self.write("db/migrations/001_init.sql", "CREATE TABLE a (id INT PRIMARY KEY, x TEXT);\n")
        self.write("db/migrations/001_init.down.sql", "DROP TABLE a;\n")
        self.write("queries/q.sql", "SELECT * FROM a WHERE id = $1;\n")
        p = run_guard("postgres", ".", cwd=self.t, timeout=900)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("1 unit(s) selected, 1 checked; 1 file(s) excluded", p.stdout)


@requires_cadical
@requires_kernel
class WaiverTest(_Tmp):
    def setUp(self):
        super().setUp()
        self.write("app/compose.yml", UNSAFE_COMPOSE)
        self.write("other/compose.yml", SAFE_COMPOSE)

    def waivers(self, *entries: str) -> Path:
        return self.write("waivers.toml", 'schema = "xiryu-guard-waivers/v1"\n' + "".join(entries))

    @staticmethod
    def w(target: str, check: str, reason: str = "legacy edge proxy, OPS-1", expires: str | None = None, extra: str = "") -> str:
        return (f'[[waiver]]\ntarget = "{target}"\ncheck = "{check}"\nreason = "{reason}"\n'
                + (f"expires = {expires}\n" if expires else "") + extra)

    def test_valid_waivers_turn_fail_into_pass_and_strict_shows_them(self):
        future = (dt.date.today() + dt.timedelta(days=365)).isoformat()
        wf = self.waivers(self.w("app/compose.yml", "compose.no-public-port", expires=future),
                          self.w("app/*", "compose.healthcheck"),
                          self.w("nowhere/**", "*", reason="old exception"))
        p = run_guard("compose", ".", "--waivers", str(wf), cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("[guard] Result: PASS", p.stdout)
        self.assertIn("2 finding(s) waived, 0 expired, 1 unused (--strict lists every waiver decision)", p.stdout)
        self.assertNotIn("[guard] WAIVED", p.stdout)
        p = run_guard("compose", ".", "--waivers", str(wf), "--strict", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"[guard] WAIVED app/compose.yml: compose.no-public-port: waiver #1: legacy edge proxy, OPS-1 (expires {future})", p.stdout)
        self.assertIn("(no expiry)", p.stdout)
        self.assertIn("[guard] UNUSED waiver #3 (nowhere/**, *): old exception", p.stdout)
        audit = [json.loads(ln[len("[guard] AUDIT "):]) for ln in p.stderr.splitlines() if ln.startswith("[guard] AUDIT ")]
        self.assertEqual(sorted(a["event"] for a in audit), ["applied", "applied", "unused"])
        self.assertTrue(all(a["schema"] == "xiryu-guard-audit/v1" and a["reason"] for a in audit))
        log = self.t / "audit.jsonl"
        p = run_guard("compose", ".", "--waivers", str(wf), "--strict", "--audit-log", str(log), cwd=self.t)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn("[guard] AUDIT", p.stderr)
        recs = [json.loads(x) for x in log.read_text().splitlines()]
        self.assertEqual(len(recs), 3)
        self.assertEqual({r["unit"] for r in recs if r["event"] == "applied"}, {"app/compose.yml"})

    def test_expired_waiver_fails_even_unmatched_and_does_not_waive(self):
        yesterday = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)).isoformat()
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        wf = self.waivers(self.w("app/compose.yml", "*", expires=yesterday))
        p = run_guard("compose", ".", "--waivers", str(wf), cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[guard] FAIL app/compose.yml: compose.no-public-port:", p.stdout)
        self.assertIn(f"waiver #1 for this finding expired on {yesterday}", p.stdout)
        self.assertIn(f"[guard] FAIL waiver #1 (app/compose.yml, *) expired on {yesterday}", p.stdout)
        # Expired, matching nothing: still a failure (the exception is due).
        wf = self.waivers(self.w("app/compose.yml", "*", expires=today), self.w("gone/**", "*", expires=yesterday))
        p = run_guard("compose", ".", "--waivers", str(wf), cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("[guard] FAIL waiver #2 (gone/**, *) expired", p.stdout)
        self.assertNotIn("FAIL app/compose.yml", p.stdout)  # expiring today is still valid

    def test_waivers_cannot_hide_errors_and_must_be_explicit(self):
        self.write("broken/compose.yml", "services: [\n")
        wf = self.waivers(self.w("**", "*"))
        p = run_guard("compose", ".", "--waivers", str(wf), cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("[guard] ERROR broken/compose.yml", p.stdout)
        for body, want in (
            ('[[waiver]]\ntarget = "app/**"\ncheck = "*"\n', "missing required key 'reason'"),
            ('[[waiver]]\ntarget = "app/**"\nreason = "because"\n', "missing required key 'check'"),
            ('[[waiver]]\ncheck = "*"\nreason = "because"\n', "missing required key 'target'"),
            ('[[waiver]]\ntarget = "app/**"\ncheck = "*"\nreason = " "\n', "must not be empty"),
            ('[[waiver]]\ntarget = "app/**"\ncheck = "*"\nreason = "ok then"\nexpires = "soon"\n', "expected a date"),
            ('[[waiver]]\ntarget = "app/**"\ncheck = "*"\nreason = "ok then"\nsilent = true\n', "unknown key"),
            ('[[waiver]]\ntarget = "/abs/**"\ncheck = "*"\nreason = "ok then"\n', "relative pattern"),
        ):
            with self.subTest(want=want):
                wf = self.waivers(body)
                p = run_guard("compose", ".", "--waivers", str(wf), cwd=self.t)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn(want, p.stderr)
        p = run_guard("compose", ".", "--audit-log", str(self.t / "a.jsonl"), cwd=self.t)
        self.assertEqual(p.returncode, 2)
        self.assertIn("--audit-log records waiver decisions", p.stderr)


@requires_cadical
@requires_kernel
class NarrowingAndStdinTest(_Tmp):
    def test_include_exclude_and_changed_files(self):
        self.write("a/compose.yml", UNSAFE_COMPOSE)
        self.write("b/compose.yml", SAFE_COMPOSE)
        self.write("b/docker-compose.override.yml", UNSAFE_COMPOSE)
        p = run_guard("compose", ".", "--exclude", "a/**", "--exclude", "**/*.override.yml", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("2 file(s) excluded", p.stdout)
        p = run_guard("compose", ".", "--include", "b/compose.yml", cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout)
        ch = self.write("changed.txt", "./b/compose.yml\nREADME.md\n")
        p = run_guard("compose", ".", "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("1 unit(s) selected", p.stdout)
        ch.write_text("docs/x.md\n")
        p = run_guard("compose", ".", "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("[guard] Nothing to check", p.stdout)
        # Without --changed-files, matching nothing is a misconfiguration, not a pass.
        p = run_guard("compose", ".", "--include", "nothing/*.yml", cwd=self.t)
        self.assertEqual(p.returncode, 2)
        self.assertIn("no input matched", p.stderr)
        p = run_guard("compose", "missing-dir", cwd=self.t)
        self.assertEqual(p.returncode, 2)
        self.assertIn("target not found", p.stderr)

    @requires_cadical
    @requires_kernel
    def test_changed_files_deleted_manifest_reselects_its_directory(self):
        # Review finding: a PR that only deletes the default-deny NetworkPolicy selected no unit -> PASS.
        self.write("app/deploy.yaml", textwrap.dedent("""\
            apiVersion: apps/v1
            kind: Deployment
            metadata: {name: web, namespace: prod}
            spec:
              replicas: 2
              selector: {matchLabels: {app: web}}
              template:
                metadata: {labels: {app: web}}
                spec:
                  containers: [{name: web, image: nginx}]
            """))
        full = run_guard("k8s", ".", "--checks", "k8s.default-deny-ingress", cwd=self.t)
        self.assertEqual(full.returncode, 1, full.stdout + full.stderr)
        ch = self.write("changed.txt", "app/netpol.yaml\n")  # deleted: no longer on disk
        p = run_guard("k8s", ".", "--checks", "k8s.default-deny-ingress", "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("1 unit(s) selected", p.stdout)
        # A file unit is not re-selected by a sibling change.
        self.write("a/compose.yml", UNSAFE_COMPOSE)
        ch.write_text("a/README.md\n")
        p = run_guard("compose", ".", "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("[guard] Nothing to check", p.stdout)

    def test_changed_files_refuses_git_quoted_names_and_bad_stdin_name(self):
        ch = self.write("changed.txt", '"app/x\\"y.yaml"\n')
        p = run_guard("compose", ".", "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("quoted path", p.stderr)
        for name in ("./", "..", "/abs/x"):
            with self.subTest(name=name):
                p = run_guard("compose", "--from-stdin", "--stdin-name", name, stdin=SAFE_COMPOSE, cwd=self.t)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("give a relative name", p.stderr)

    def test_changed_waivers_or_pack_file_rechecks_every_unit(self):
        # Review finding: removing the waiver that approved a violation, with only the waivers file in the change
        # list, selected no unit -> "0 selected, 0 checked, PASS" (exit 0), also with --strict.
        self.write("app/compose.yml", UNSAFE_COMPOSE)
        self.write("ok/compose.yml", SAFE_COMPOSE)
        wf = self.write(".xiryu/waivers.toml", 'schema = "xiryu-guard-waivers/v1"\n')  # the waiver was removed
        ch = self.write("changed.txt", ".xiryu/waivers.toml\n")
        for extra in ((), ("--strict",)):
            with self.subTest(extra=extra):
                p = run_guard("compose", ".", "--waivers", str(wf), "--changed-files", str(ch), *extra, cwd=self.t)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("[guard] Changed: .xiryu/waivers.toml (waivers file) changes the check conditions", p.stdout)
                self.assertIn("2 unit(s) selected, 2 checked", p.stdout)
                self.assertIn("[guard] FAIL app/compose.yml: compose.no-public-port:", p.stdout)
        # The same waivers file given relatively (./) and listed with ./: still recognized.
        ch.write_text("./.xiryu/waivers.toml\n")
        p = run_guard("compose", ".", "--waivers", "./.xiryu/waivers.toml", "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        # A custom pack file changed alone: every unit of the pack is re-checked.
        pack = self.write("packs/mini.toml", VALID_PACK)
        ch.write_text("packs/mini.toml\n")
        p = run_guard(str(pack), ".", "--exclude", "packs/**", "--exclude", ".xiryu/**", "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("(pack file) changes the check conditions", p.stdout)
        self.assertIn("[guard] FAIL app/compose.yml: c.public:", p.stdout)
        # A changed releases manifest also re-selects sql_migration *file* units of its directory (they read it).
        self.write("db/001_a.sql", "CREATE TABLE a (id INT PRIMARY KEY);\n")
        self.write("db/002_b.sql", "CREATE TABLE b (id INT PRIMARY KEY);\n")
        self.write("db/releases.toml", "")
        sql_pack = self.write("packs/sqlfile.toml", textwrap.dedent("""\
            schema = "xiryu-guard-pack/v1"
            [pack]
            name = "sqlfile"
            extractor = "sql_migration"
            dialect = "postgres"
            unit = "file"
            releases = "releases.toml"
            [target]
            include = ["db/*.sql"]
            [[check]]
            id = "sql.zero-downtime-lock"
            property = "zero_downtime_lock"
            message = "lock"
            hint = "use CONCURRENTLY"
            """))
        ch.write_text("db/releases.toml\n")
        p = run_guard(str(sql_pack), ".", "--changed-files", str(ch), cwd=self.t, timeout=900)
        self.assertIn("2 unit(s) selected", p.stdout, p.stdout + p.stderr)
        # Unchanged conditions: still only the changed units (no behaviour change for other lists).
        ch.write_text("docs/x.md\n")
        p = run_guard("compose", ".", "--waivers", str(wf), "--changed-files", str(ch), cwd=self.t)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("[guard] Nothing to check", p.stdout)
        self.assertNotIn("[guard] Changed:", p.stdout)

    def test_changed_files_keeps_backslash_on_posix(self):
        # Review finding: on POSIX `app\\prod/compose.yml` is a legal name; rewriting `\\` to `/` never matched it.
        if os.sep == "/":
            self.assertEqual(guard._norm_listed("./app\\prod/compose.yml"), "app\\prod/compose.yml")
            self.write("app\\prod/compose.yml", UNSAFE_COMPOSE)
            ch = self.write("changed.txt", "app\\prod/compose.yml\n")
            p = run_guard("compose", ".", "--changed-files", str(ch), cwd=self.t)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("1 unit(s) selected", p.stdout)
            self.assertIn("[guard] FAIL app\\prod/compose.yml: compose.no-public-port:", p.stdout)
        else:  # Windows: `\\` is the separator, listed paths are normalized to `/`
            self.assertEqual(guard._norm_listed(".\\app\\prod\\compose.yml"), "app/prod/compose.yml")

    def test_unreadable_directory_is_an_error_not_a_pass(self):
        # Review finding: os.walk() without onerror dropped unreadable directories -> PASS without their files.
        self.write("ok/compose.yml", SAFE_COMPOSE)
        locked = self.t / "locked"
        self.write("locked/compose.yml", UNSAFE_COMPOSE)
        if os.name != "posix" or os.geteuid() == 0:
            return  # chmod cannot hide a directory here; DiscoveryFailClosedTest covers discover() itself
        locked.chmod(0)
        try:
            if os.access(locked, os.R_OK):
                return
            p = run_guard("compose", ".", cwd=self.t)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("[guard] ERROR locked: skipped: not checked: cannot read it (Permission denied)", p.stdout)
            self.assertIn("[guard]   hint: make it readable", p.stdout)
            # Explicitly excluded: accepted, not reported.
            p = run_guard("compose", ".", "--exclude", "locked/**", cwd=self.t)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            # --changed-files: kept when a change lies below it, dropped when the change is elsewhere.
            ch = self.write("changed.txt", "locked/compose.yml\n")
            p = run_guard("compose", ".", "--changed-files", str(ch), cwd=self.t)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("[guard] ERROR locked: skipped", p.stdout)
            ch.write_text("ok/compose.yml\n")
            p = run_guard("compose", ".", "--changed-files", str(ch), cwd=self.t)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        finally:
            locked.chmod(0o755)

    def test_explicit_file_is_selected_but_not_necessarily_checked(self):
        # docs/guard.en.md: a file named explicitly bypasses the include globs (selected) ...
        self.write("deploy/stack.yml", UNSAFE_COMPOSE)  # not matched by the compose pack's include globs
        p = run_guard("compose", "deploy/stack.yml", cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[guard] FAIL deploy/stack.yml: compose.no-public-port:", p.stdout)
        # ... but it is checked only if the extractor reads it: an undetectable format is not applicable, and a run
        # that checked nothing is an ERROR; NOT_APPLICABLE is not a SARIF result.
        self.write("notes.yml", "hello: world\n")
        out = self.t / "na.sarif"
        p = run_guard("compose", "notes.yml", "-v", "--sarif", str(out), cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("[guard] n/a notes.yml:", p.stdout)
        self.assertIn("[guard] ERROR nothing was checked", p.stdout)
        doc = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(doc["runs"][0]["results"], [])
        self.assertFalse(doc["runs"][0]["invocations"][0]["executionSuccessful"])

    def test_from_stdin_and_its_argument_rules(self):
        p = run_guard("compose", "--from-stdin", "--stdin-name", "deploy/compose.yml", stdin=UNSAFE_COMPOSE, cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[guard] FAIL deploy/compose.yml: compose.no-public-port:", p.stdout)
        tf = (FIX / "tf_plan_unsafe.json").read_text()
        p = run_guard("terraform", "--from-stdin", stdin=tf, cwd=self.t)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("[guard] FAIL stdin: tf.no-public-db:", p.stdout)
        p = run_guard("terraform", "--from-stdin", stdin=UNSAFE_COMPOSE, cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("stdin is compose, but pack 'terraform' reads terraform", p.stdout)
        p = run_guard("postgres", "--from-stdin", stdin="CREATE TABLE a (id INT PRIMARY KEY, x TEXT);\n", cwd=self.t, timeout=900)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        for argv, want in (
            (["compose", "--from-stdin", "x"], "do not also give targets"),
            (["compose", "--stdin-name", "x"], "--stdin-name requires --from-stdin"),
            (["compose", "--from-stdin", "--releases", "r.toml"], "applies to sql_migration packs only"),
            (["compose", "--checks", "nope"], "unknown check id"),
        ):
            with self.subTest(argv=argv):
                p = run_guard(*argv, stdin="", cwd=self.t)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn(want, p.stderr)

    def test_checks_subset(self):
        self.write("a/compose.yml", UNSAFE_COMPOSE)
        p = run_guard("compose", ".", "--checks", "compose.healthcheck", cwd=self.t)
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("compose.no-public-port", p.stdout.split("\n", 1)[1])


@requires_cadical
@requires_kernel
class SarifTest(_Tmp):
    def test_sarif_document_is_sarif_2_1_0_with_waiver_suppression(self):
        self.write("app/compose.yml", UNSAFE_COMPOSE)
        self.write("dir with space/compose.yml", UNSAFE_COMPOSE)
        self.write("broken/compose.yml", "services: [\n")
        wf = self.write("w.toml", 'schema = "xiryu-guard-waivers/v1"\n[[waiver]]\ntarget = "app/compose.yml"\n'
                                  'check = "compose.healthcheck"\nreason = "batch job, no probe"\n')
        out = self.t / "reports" / "guard.sarif"
        p = run_guard("compose", ".", "--waivers", str(wf), "--sarif", str(out), cwd=self.t)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        doc = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(sarif_problems(doc), [])
        run = doc["runs"][0]
        self.assertEqual(run["tool"]["driver"]["name"], "xiryu-guard")
        self.assertFalse(run["invocations"][0]["executionSuccessful"])
        by = {(r["ruleId"], r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]): r for r in run["results"]}
        public = by[("compose.no-public-port", "app/compose.yml")]
        self.assertEqual(public["level"], "error")
        self.assertNotIn("suppressions", public)
        self.assertEqual(public["locations"][0]["physicalLocation"]["region"]["startLine"], 4)  # `ports:` line
        waived = by[("compose.healthcheck", "app/compose.yml")]
        self.assertEqual(waived["suppressions"], [{"kind": "external", "status": "accepted", "justification": "batch job, no probe"}])
        self.assertIn(("compose.no-public-port", "dir%20with%20space/compose.yml"), by)
        self.assertIn(("xiryu-guard/no-verdict", "broken/compose.yml"), by)
        self.assertNotIn("VERIFIED", json.dumps(run["results"]))

    def test_sarif_written_for_a_clean_run_and_for_an_invalid_pack(self):
        self.write("ok/compose.yml", SAFE_COMPOSE)
        out = self.t / "clean.sarif"
        p = run_guard("compose", ".", "--sarif", str(out), cwd=self.t)
        self.assertEqual(p.returncode, 0)
        doc = json.loads(out.read_text())
        self.assertEqual(sarif_problems(doc), [])
        self.assertEqual(doc["runs"][0]["results"], [])
        self.assertTrue(doc["runs"][0]["invocations"][0]["executionSuccessful"])
        bad = self.write("bad.toml", "schema = 1\n")
        out2 = self.t / "bad.sarif"
        p = run_guard(str(bad), ".", "--sarif", str(out2), cwd=self.t)
        self.assertEqual(p.returncode, 2)
        doc = json.loads(out2.read_text())
        self.assertEqual(sarif_problems(doc), [])
        self.assertIn("schema must be", doc["runs"][0]["invocations"][0]["toolExecutionNotifications"][0]["message"]["text"])


class DiscoveryFailClosedTest(_Tmp):
    """discover() itself (no solver): unreadable entries are reported, never dropped (review finding)."""

    def test_walk_error_and_stat_error_become_skipped_entries(self):
        from unittest import mock

        self.write("ok/compose.yml", SAFE_COMPOSE)
        self.write("locked/compose.yml", UNSAFE_COMPOSE)
        self.write("gone/compose.yml", UNSAFE_COMPOSE)
        real_walk = os.walk

        def walk(top, topdown=True, onerror=None, followlinks=False):
            for root, dirs, files in real_walk(top, topdown=topdown, followlinks=followlinks):
                if Path(root).name == "locked":
                    err = PermissionError(13, "Permission denied", root)
                    if onerror is not None:
                        onerror(err)
                    dirs[:] = []
                    continue
                yield root, dirs, files

        real_lstat = Path.lstat

        def lstat(self_path, *a, **kw):
            if self_path.parent.name == "gone":
                raise PermissionError(13, "Permission denied", str(self_path))
            return real_lstat(self_path, *a, **kw)

        inc = ("**/compose.yml",)
        old = Path.cwd()
        os.chdir(self.t)  # discover() reports paths relative to the working directory
        try:
            cwd = Path.cwd()  # Match the CLI even when TMPDIR goes through a symlink.
            with mock.patch.object(guard.os, "walk", walk), mock.patch.object(Path, "lstat", lstat):
                d = guard.discover(["."], inc, (), cwd, helm_skip=False)
                excl = guard.discover(["."], inc, ("locked/**", "gone/**"), cwd, helm_skip=False)
        finally:
            os.chdir(old)
        self.assertEqual([r for r, _ in d.files], ["ok/compose.yml"])
        self.assertEqual(sorted(d.skipped), [("gone/compose.yml", "cannot read it (Permission denied)"),
                                             ("locked", "cannot read it (Permission denied)")])
        self.assertEqual(d.unreadable, {"locked", "gone/compose.yml"})
        self.assertEqual(excl.skipped, [])  # explicitly excluded: accepted


class DocsMatchBehaviourTest(unittest.TestCase):
    """docs/guard.en.md statements the review found stronger than the code (selection, SQL hint, SARIF scope)."""

    def test_docs_state_selection_changed_files_and_sarif_scope(self):
        doc = (REPO / "docs" / "guard.en.md").read_text(encoding="utf-8")
        flat = " ".join(doc.split())
        self.assertNotIn("named explicitly are always checked", flat)
        self.assertIn("A file named explicitly is always *selected*", flat)
        self.assertIn("only *checked* if the extractor reads it", flat)
        self.assertNotIn("(--changed-files) ...", flat)
        self.assertIn("`--changed-files` does not help here", flat)
        self.assertIn("Every result other than `VERIFIED` and `NOT_APPLICABLE` is a SARIF result", flat)
        self.assertIn("A listed waivers file (`--waivers`) or pack file", flat)


@requires_cadical
@requires_kernel
class GuardExamplesTest(unittest.TestCase):
    """examples/guard/ (listed in tests/test_examples.py GUARD_EXAMPLES)."""

    def test_examples(self):
        for argv, code in (
            (["compose", "examples/guard/compose_safe"], 0),
            (["compose", "examples/guard/compose_unsafe"], 1),
            (["k8s", "examples/guard/k8s_safe"], 0),
            (["k8s", "examples/guard/k8s_unsafe"], 1),
            (["compose", "examples/guard", "--waivers", "examples/guard/waivers.toml", "--strict"], 0),
            (["examples/guard/custom_pack.toml", "examples/guard"], 1),
        ):
            with self.subTest(argv=argv):
                p = run_guard(*argv)
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)


class GlobTest(unittest.TestCase):
    def test_semantics(self):
        cases = [
            ("**/*.yml", "a.yml", True), ("**/*.yml", "a/b/c.yml", True), ("**/*.yml", "a/b.yaml", False),
            ("a/**", "a/x/y", True), ("a/**", "b/x", False), ("**", "x/y/z", True),
            ("**/migrations/**/*.sql", "db/migrations/001.sql", True),
            ("**/migrations/**/*.sql", "db/migrations/pg/001.sql", True),
            ("**/migrations/**/*.sql", "db/migration/001.sql", False),
            ("*.yml", "a/b.yml", False), ("?.yml", "a.yml", True), ("?.yml", "ab.yml", False),
            ("**/docker-compose*.yml", "x/docker-compose.prod.yml", True),
        ]
        for pat, path, want in cases:
            with self.subTest(pat=pat, path=path):
                self.assertEqual(guard.Glob(pat).match(path), want)
        with self.assertRaises(guard.GuardError):
            guard.Glob("a**b")
        self.assertTrue(guard._wild_regex("svc_*_public").match("svc_api_public"))
        self.assertFalse(guard._wild_regex("svc_*_public").match("svc_api_publicx"))

    def test_untrusted_patterns_match_in_bounded_time(self):
        # Review finding: `**/` x 12 or `*a` x 8 as a backtracking regex took > 60 s / 2.3 s.
        import time
        t0 = time.monotonic()
        self.assertFalse(guard.Glob("**/" * 12 + "x").match("a/" * 60 + "y"))
        self.assertFalse(guard.Glob("*a" * 40 + "b").match("a" * 250))
        self.assertFalse(guard._wild_regex("*a" * 30 + "b").match("a" * 64))
        self.assertLess(time.monotonic() - t0, 2.0)


class SarifValidatorTest(unittest.TestCase):
    """The hand-written SARIF check rejects broken documents (fault injection on the validator)."""

    def doc(self):
        return guard.sarif_document(
            guard.load_pack("compose"),
            [guard.Finding("a.yml", "compose.no-public-port", None, "VIOLATION", "m", "h", ("a.yml", 3))],
            version="0", exit_code=1, notifications=[], waivers_path=None,
        )

    def test_good_document_passes(self):
        self.assertEqual(sarif_problems(self.doc()), [])

    def test_each_breakage_is_caught(self):
        def mutate(fn):
            d = json.loads(json.dumps(self.doc()))
            fn(d)
            return sarif_problems(d)

        res = lambda d: d["runs"][0]["results"][0]  # noqa: E731
        for name, fn in (
            ("version", lambda d: d.update(version="2.0.0")),
            ("driver name", lambda d: d["runs"][0]["tool"]["driver"].pop("name")),
            ("message", lambda d: res(d).pop("message")),
            ("level", lambda d: res(d).update(level="fatal")),
            ("ruleIndex", lambda d: res(d).update(ruleIndex=1)),
            ("uri", lambda d: res(d)["locations"][0]["physicalLocation"]["artifactLocation"].update(uri="a b.yml")),
            ("startLine", lambda d: res(d)["locations"][0]["physicalLocation"]["region"].update(startLine=0)),
            ("suppression kind", lambda d: res(d).update(suppressions=[{"status": "accepted"}])),
            ("executionSuccessful", lambda d: d["runs"][0]["invocations"][0].pop("executionSuccessful")),
            ("base uri", lambda d: d["runs"][0]["originalUriBaseIds"]["%SRCROOT%"].update(uri="file:///x")),
        ):
            with self.subTest(name=name):
                self.assertTrue(mutate(fn), name)


if __name__ == "__main__":
    unittest.main()
