"""Issue #36: `xiryu guard` follows the agent output contract.

* one `[xiryu] Scope: ...; unmodeled: ...` line per run that says what a guard verdict covers (per unit, per
  check, bounded, on what the pack's extractor read) and counts every selected unit without a verdict, every
  not-applicable unit, skipped and excluded file and waived violation; `not a proof` when no unit has a verdict;
* compact versioned `--json` / `--json-out` (`xiryu-guard/v1`) that lists every selected unit, every skipped file
  and every (unit, check) result, and agrees with the human output of the same run;
* the human report, verdicts and exit codes are unchanged apart from the Scope line (tests/test_guard.py,
  tests/test_guard_action.py).

`guard_report_problems` returns a list of problems, so a fault-injected document (a dropped unit or result, an
overclaiming Scope) is shown to be rejected.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, cadical_path, requires_cadical, requires_kernel  # noqa: E402
from test_guard import run_guard  # noqa: E402

import agent_output  # noqa: E402
import guard  # noqa: E402

TOP_KEYS = ["schema", "exit_code", "result", "pack", "scope", "unmodeled", "summary", "waivers", "notes", "units",
            "skipped", "results", "error"]
UNIT_KEYS = ["unit", "files", "files_not_applicable", "files_skipped", "outcome", "exit_code"]
RESULT_KEYS = ["unit", "check", "entity", "status", "exit_code", "message", "hint", "location", "waiver",
               "expired_waiver"]
TIMING = re.compile(r"in \d+\.\d+s")
# Kept here, not imported from guard, so that a status missing from guard's lists is caught.
VERDICT = {"VERIFIED", "VIOLATION", "WAIVED"}
NO_VERDICT = ("ERROR", "SPEC ERROR", "DOMAIN MISMATCH", "INCONCLUSIVE", "VACUOUS", "REJECTED")


def _outcome(statuses: list[str], skipped_files: list[str]) -> str:
    if skipped_files:
        return "no_verdict"  # a directory unit's checks combine its files
    if statuses and all(s == "NOT_APPLICABLE" for s in statuses):
        return "not_applicable"
    if statuses and all(s in VERDICT or s == "NOT_APPLICABLE" for s in statuses):
        return "verdict"
    return "no_verdict"


def guard_report_problems(doc: dict, human: str | None = None) -> list[str]:
    """Everything an `xiryu-guard/v1` document must satisfy (and, given the human stdout of the same run, agree
    with). Empty list = consistent and not overclaiming."""
    p: list[str] = []
    if list(doc) != TOP_KEYS:
        return [f"top-level keys {list(doc)} != {TOP_KEYS}"]
    if doc["schema"] != guard.REPORT_SCHEMA:
        p.append(f"schema {doc['schema']}")
    if doc["result"] != guard.RESULT_LABELS.get(doc["exit_code"], "ERROR"):
        p.append(f"result {doc['result']} does not match exit_code {doc['exit_code']}")
    if doc["error"] is not None:
        if doc["scope"] != "not a proof (no verdict)" or doc["results"] or doc["units"]:
            p.append("an error document claims results or a scope")
        return p
    units, results, skipped = doc["units"], doc["results"], doc["skipped"]
    s = doc["summary"]
    for u in units:
        if list(u) != UNIT_KEYS:
            p.append(f"unit keys {list(u)}")
    for r in results:
        if list(r) != RESULT_KEYS:
            p.append(f"result keys {list(r)}")
    # every result belongs to a reported unit, a reported skipped file or an expired waiver
    names = {u["unit"] for u in units}
    skipped_paths = {x["path"] for x in skipped}
    for r in results:
        ok = (r["unit"] in names or (r["check"] == "skipped" and r["unit"] in skipped_paths)
              or (r["check"] == "waiver" and r["unit"].startswith("waiver #")))
        if not ok:
            p.append(f"result for {r['unit']!r} ({r['check']}) belongs to no reported unit")
    if {r["unit"] for r in results if r["check"] == "skipped"} != skipped_paths:
        p.append("skipped files and their ERROR results differ")
    # every unit's outcome follows from its results; every unit has at least one result
    directory = (doc.get("pack") or {}).get("unit") == "directory"
    for u in units:
        if not set(u["files_not_applicable"]) <= set(u["files"]):
            p.append(f"unit {u['unit']}: files_not_applicable not among its files")
        # recomputed from the top-level `skipped` list, not taken from the unit record
        sk = sorted(x for x in skipped_paths if directory and Path(x).parent.as_posix() == u["unit"])
        if sorted(u["files_skipped"]) != sk:
            p.append(f"unit {u['unit']}: files_skipped {u['files_skipped']} != skipped entries in its directory {sk}")
        st = [r["status"] for r in results if r["unit"] == u["unit"]]
        if not st:
            p.append(f"unit {u['unit']} has no result")
        if u["outcome"] != _outcome(st, sk):
            p.append(f"unit {u['unit']} outcome {u['outcome']} but results {st}, skipped {sk}")
        if sk and u["exit_code"] < 2:
            p.append(f"unit {u['unit']} has a skipped file but exit_code {u['exit_code']}")
    if doc["exit_code"] < max((r["exit_code"] for r in results), default=0):
        p.append("exit_code is below a result's exit code")
    # summary counts
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    if s["results"] != counts:
        p.append(f"summary.results {s['results']} != results {counts}")
    by = {o: sum(1 for u in units if u["outcome"] == o) for o in ("verdict", "no_verdict", "not_applicable")}
    if (s["units_selected"], s["units_with_verdict"], s["units_without_verdict"], s["units_not_applicable"]) != (
        len(units), by["verdict"], by["no_verdict"], by["not_applicable"]
    ):
        p.append(f"summary unit counts {s} != units {by} of {len(units)}")
    if s["files_skipped"] != len(skipped):
        p.append("summary.files_skipped != len(skipped)")
    # the Scope line states exactly these numbers, and `not a proof` iff no unit has a verdict
    sc = doc["scope"]
    waived = counts.get("WAIVED", 0)
    for frag in (
        f"{by['verdict']} of {len(units)} selected unit(s) with a verdict on every applicable check",
        f"no verdict: {by['no_verdict']} unit(s)",
        f"not applicable: {by['not_applicable']} unit(s)",
        f"skipped: {len(skipped)} selected file(s) not read (ERROR)",
        f"excluded: {s['files_excluded']} file(s)",
        f"waived: {waived} violation(s)",
        "per unit",
        "bounded",
    ):
        if frag not in sc:
            p.append(f"scope lacks {frag!r}")
    if sc.startswith("not a proof") != (by["verdict"] == 0):
        p.append(f"scope `not a proof` prefix wrong for {by['verdict']} unit(s) with a verdict")
    for nv in NO_VERDICT:
        n = sum(1 for r in results if r["status"] == nv and r["check"] != "skipped")
        if n and f"{n} {nv} result(s)" not in sc:
            p.append(f"scope does not count {n} {nv} result(s)")
    n_skip_units = sum(1 for u in units if u["files_skipped"])
    if n_skip_units and f"{n_skip_units} unit(s) with a skipped file" not in sc:
        p.append(f"scope does not count {n_skip_units} unit(s) with a skipped file")
    na_files = sum(len(u["files_not_applicable"]) for u in units if u["outcome"] != "not_applicable")
    if na_files and f"{na_files} file(s) not read in other units" not in sc:
        p.append(f"scope does not count {na_files} not-applicable file(s) inside units")
    if "not a proof that the files match what runs" not in doc["unmodeled"]:
        p.append("unmodeled lacks the deployed-system caveat")
    if human is not None:
        lines = human.splitlines()
        scope_lines = [ln for ln in lines if ln.startswith("[xiryu] Scope: ")]
        if scope_lines != [agent_output.scope_line(doc["scope"], doc["unmodeled"])]:
            p.append(f"human Scope line(s) {scope_lines} != JSON scope/unmodeled")
        if f"[guard] Result: {doc['result']}" not in lines:
            p.append("human Result line differs")
        m = re.search(r"^\[guard\] Summary: (\d+) unit\(s\) selected, \d+ checked; (\d+) file\(s\) excluded, (\d+) skipped; "
                      r"results: (.*)$", human, flags=re.M)
        if not m:
            p.append("no human Summary line")
        else:
            hc = {} if m.group(4) == "none" else {k: int(n) for n, k in re.findall(r"(\d+) ([A-Z_ ]+?)(?:,|$)", m.group(4))}
            if (int(m.group(1)), int(m.group(2)), int(m.group(3))) != (len(units), s["files_excluded"], len(skipped)):
                p.append("human Summary unit/file counts differ from JSON")
            if hc != counts:
                p.append(f"human Summary results {hc} != JSON {counts}")
    return p


SAFE_COMPOSE = 'services:\n  w:\n    image: x\n    healthcheck:\n      test: ["CMD", "true"]\n'
K8S_APP_WITH_PDB_AND_POLICY = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web-api
  labels:
    app: web-api
spec:
  replicas: 3
  selector:
    matchLabels:
      app: web-api
  template:
    metadata:
      labels:
        app: web-api
    spec:
      containers:
        - name: web-api
          image: ghcr.io/example/web-api:1.4.2
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: web-api-pdb
spec:
  minAvailable: 2
  selector:
    matchLabels:
      app: web-api
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny-ingress
spec:
  podSelector: {}
  policyTypes:
    - Ingress
  ingress: []
"""


def _mixed_tree(root: Path) -> None:
    """One safe and one waived-unsafe compose file, a not-applicable YAML file, a broken one, a symlink."""
    (root / "a").mkdir()
    (root / "b").mkdir()
    (root / "c").mkdir()
    (root / "a" / "compose.yml").write_text('services:\n  web:\n    image: nginx\n    ports:\n      - "80:80"\n', encoding="utf-8")
    (root / "b" / "compose.yml").write_text("hello: 1\n", encoding="utf-8")
    (root / "c" / "compose.yml").write_text("services: [\n", encoding="utf-8")
    (root / "safe.yml").write_text('services:\n  w:\n    image: x\n    healthcheck:\n      test: ["CMD", "true"]\n', encoding="utf-8")
    (root / "skip.yml").write_text("services: {}\n", encoding="utf-8")
    os.symlink("../a/compose.yml", root / "b" / "link.yml")
    (root / "w.toml").write_text(
        'schema = "xiryu-guard-waivers/v1"\n[[waiver]]\ntarget = "a/*"\ncheck = "compose.no-public-port"\nreason = "test"\n',
        encoding="utf-8",
    )


@requires_cadical
@requires_kernel
@unittest.skipIf(sys.platform == "win32", "symbolic links")
class GuardJsonContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        _mixed_tree(cls.root)
        cls.args = ["compose", "--include", "**/*.yml", "--exclude", "skip.yml", "--waivers", "w.toml", "."]
        cls.human = run_guard("--json-out", "out.json", *cls.args, cwd=cls.root)
        cls.doc = json.loads((cls.root / "out.json").read_text(encoding="utf-8"))
        cls.compact = run_guard("--json", *cls.args, cwd=cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_mixed_run_is_consistent_and_counts_every_unit(self):
        self.assertEqual(self.human.returncode, 2, self.human.stdout + self.human.stderr)
        self.assertEqual(guard_report_problems(self.doc, self.human.stdout), [])
        d = self.doc
        self.assertEqual(
            {u["unit"]: u["outcome"] for u in d["units"]},
            {"safe.yml": "verdict", "a/compose.yml": "verdict", "b/compose.yml": "not_applicable",
             "c/compose.yml": "no_verdict"},
        )
        self.assertEqual(d["skipped"], [{"path": "b/link.yml", "reason": "symbolic link (not followed)"}])
        self.assertEqual(d["summary"]["files_excluded"], 1)
        self.assertEqual(d["waivers"], {"file": "w.toml", "total": 1, "applied": 1, "expired": 0, "unused": 0})
        waived = [r for r in d["results"] if r["status"] == "WAIVED"]
        self.assertEqual(len(waived), 1)
        self.assertEqual(waived[0]["waiver"]["reason"], "test")
        # VERIFIED and NOT_APPLICABLE results are in the JSON although the human output (without -v) hides them.
        self.assertIn("VERIFIED", {r["status"] for r in d["results"]})
        self.assertIn("NOT_APPLICABLE", {r["status"] for r in d["results"]})
        for frag in ("2 of 4 selected unit(s) with a verdict", "no verdict: 1 unit(s) (1 ERROR result(s))",
                     "not applicable: 1 unit(s)", "skipped: 1 selected file(s)", "excluded: 1 file(s)",
                     "waived: 1 violation(s)"):
            self.assertIn(frag, d["scope"])

    def test_json_stdout_is_one_line_equal_to_json_out(self):
        self.assertEqual(self.compact.returncode, 2)
        self.assertEqual(self.compact.stdout.count("\n"), 1, self.compact.stdout)
        self.assertNotIn("[guard]", self.compact.stdout)
        doc = json.loads(self.compact.stdout)
        norm = lambda d: TIMING.sub("in Xs", json.dumps(d, sort_keys=True))  # noqa: E731
        self.assertEqual(norm(doc), norm(self.doc))
        self.assertEqual(guard_report_problems(doc), [])

    def test_fault_injected_documents_are_rejected(self):
        d = self.doc

        def mut(fn):
            m = json.loads(json.dumps(d))
            fn(m)
            return m

        def overclaim(m):
            m["scope"] = m["scope"].replace("2 of 4 selected", "4 of 4 selected")

        def hide_not_applicable(m):
            m["scope"] = m["scope"].replace("not applicable: 1 unit(s)", "not applicable: 0 unit(s)")

        def hide_error_count(m):
            m["scope"] = m["scope"].replace(" (1 ERROR result(s))", "")

        def drop_skipped(m):
            m["skipped"] = []
            m["summary"]["files_skipped"] = 0

        def na_as_verdict(m):
            for u in m["units"]:
                if u["outcome"] == "not_applicable":
                    u["outcome"] = "verdict"

        mutations = {
            "unit dropped": lambda m: m["units"].pop(),
            "result dropped": lambda m: m["results"].pop(0),
            "VERIFIED results dropped": lambda m: m.__setitem__("results", [r for r in m["results"] if r["status"] != "VERIFIED"]),
            "scope overclaims units with a verdict": overclaim,
            "scope hides a not-applicable unit": hide_not_applicable,
            "scope hides the no-verdict status": hide_error_count,
            "skipped file dropped": drop_skipped,
            "not-applicable unit reported as verdict": na_as_verdict,
            "result relabelled": lambda m: m.__setitem__("result", "PASS"),
            "key renamed": lambda m: m.__setitem__("units", [{**u, "name": u.pop("unit")} for u in m["units"]]),
        }
        for label, fn in mutations.items():
            with self.subTest(mutation=label):
                m = mut(fn)
                self.assertNotEqual(m, d, "mutation did not apply")
                self.assertNotEqual(guard_report_problems(m, self.human.stdout), [], label)

    def test_human_scope_line_overclaim_is_caught(self):
        bad = self.human.stdout.replace("2 of 4 selected", "4 of 4 selected")
        self.assertNotEqual(bad, self.human.stdout)
        self.assertNotEqual(guard_report_problems(self.doc, bad), [])


@requires_cadical
@requires_kernel
class GuardScopeAndErrorsTest(unittest.TestCase):
    def test_nothing_checked_and_nothing_changed_are_not_a_proof(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "x.yml").write_text("hello: 1\n", encoding="utf-8")
            (root / "changed.txt").write_text("", encoding="utf-8")
            for extra, code in ((["x.yml"], 2), (["--changed-files", "changed.txt", "."], 0)):
                with self.subTest(args=extra):
                    p = run_guard("--json-out", "o.json", "compose", *extra, cwd=root)
                    self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                    doc = json.loads((root / "o.json").read_text(encoding="utf-8"))
                    self.assertEqual(guard_report_problems(doc, p.stdout), [])
                    self.assertTrue(doc["scope"].startswith("not a proof (no unit has a verdict)"), doc["scope"])
                    self.assertEqual(doc["summary"]["nothing_checked"], code == 2)
                    if code == 0:
                        self.assertIn("selection: only units touched by --changed-files", doc["scope"])

    def test_a_report_never_replaces_a_file_that_the_run_reads(self):
        plan = (REPO / "examples/infra/fixtures/tf_plan_safe.json").read_text(encoding="utf-8")
        sql = "CREATE TABLE a (id INT PRIMARY KEY);\n"
        for pack, name, text in (("terraform", "app/plan.json", plan), ("postgres", "app/migrations/1.sql", sql),
                                 ("postgres", "app/migrations/releases.toml", "")):
            for flag, extra in product(("--json-out", "--sarif"), (["app"], [])):
                with self.subTest(file=name, flag=flag, targets=extra), tempfile.TemporaryDirectory() as td:
                    path = Path(td) / name
                    path.parent.mkdir(parents=True)
                    (path.parent / "1.sql").write_text(sql, encoding="utf-8")
                    path.write_text(text, encoding="utf-8")
                    p = run_guard(pack, *extra, flag, name, cwd=td)
                    self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
                    self.assertIn(f"{flag} would overwrite the input {name}", p.stderr)
                    self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_an_earlier_report_that_the_globs_select_is_replaced(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "plan.json").write_bytes((REPO / "examples/infra/fixtures/tf_plan_safe.json").read_bytes())
            for _ in range(3):
                p = run_guard("terraform", ".", "--json-out", "report.json", "--sarif", "sarif.json", cwd=td)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(json.loads((Path(td) / "report.json").read_text(encoding="utf-8"))["result"], "PASS")

    def test_not_applicable_file_inside_a_directory_unit_is_visible(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app").mkdir()
            (root / "app" / "deploy.yaml").write_text(
                "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\nspec:\n  replicas: 2\n"
                "  selector:\n    matchLabels:\n      app: web\n  template:\n    metadata:\n      labels:\n"
                "        app: web\n    spec:\n      containers:\n        - name: web\n          image: nginx\n",
                encoding="utf-8",
            )
            (root / "app" / "values.yaml").write_text("image: nginx\n", encoding="utf-8")
            p = run_guard("--json-out", "o.json", "k8s", "app", cwd=root)
            doc = json.loads((root / "o.json").read_text(encoding="utf-8"))
            self.assertEqual(guard_report_problems(doc, p.stdout), [])
            [u] = doc["units"]
            self.assertEqual(u["files"], ["app/deploy.yaml", "app/values.yaml"])
            self.assertEqual(u["files_not_applicable"], ["app/values.yaml"], doc)
            self.assertIn("1 file(s) not read in other units", doc["scope"])

    def test_skipped_file_in_a_directory_unit_means_no_verdict(self):
        """Review of #65: a symlink in a k8s directory unit (to a manifest without PDB / NetworkPolicy) was skipped,
        but the unit was reported `verdict` and the scope said 1 of 1 with a verdict."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "plain").mkdir()
            (root / "plain" / "app.yml").write_text(K8S_APP_WITH_PDB_AND_POLICY, encoding="utf-8")
            os.symlink(REPO / "examples" / "infra" / "fixtures" / "k8s_deploy_unsafe.yml", root / "plain" / "link.yml")
            p = run_guard("--json-out", "o.json", "k8s", "plain", cwd=root)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            doc = json.loads((root / "o.json").read_text(encoding="utf-8"))
            self.assertEqual(guard_report_problems(doc, p.stdout), [])
            [u] = doc["units"]
            self.assertEqual((u["outcome"], u["exit_code"], u["files_skipped"]), ("no_verdict", 2, ["plain/link.yml"]))
            self.assertTrue(doc["scope"].startswith("not a proof (no unit has a verdict)"), doc["scope"])
            self.assertIn("0 of 1 selected unit(s) with a verdict", doc["scope"])
            self.assertIn("no verdict: 1 unit(s) (1 unit(s) with a skipped file)", doc["scope"])
            # without the symlink the same unit has a verdict
            (root / "plain" / "link.yml").unlink()
            p = run_guard("--json", "k8s", "plain", cwd=root)
            doc = json.loads(p.stdout)
            self.assertEqual((p.returncode, doc["units"][0]["outcome"]), (0, "verdict"), p.stderr)

    def test_argparse_error_replaces_a_stale_json_out(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for argv in (["--json-out", "st.json", "--bogus", "compose", "."], ["--json-o=st.json"],
                         ["compose", ".", "--json-out", "st.json", "--checks"]):
                with self.subTest(argv=argv):
                    (root / "st.json").write_text('{"result":"PASS"}\n', encoding="utf-8")
                    p = run_guard(*argv, cwd=root)
                    self.assertEqual((p.returncode, p.stdout), (2, ""))
                    doc = json.loads((root / "st.json").read_text(encoding="utf-8"))
                    self.assertEqual((doc["result"], doc["exit_code"]), ("ERROR", 2))
                    self.assertTrue(doc["error"].startswith("invalid arguments: "), doc["error"])
                    self.assertEqual(guard_report_problems(doc), [])
        self.assertIsNone(guard.json_out_from_argv(["check", "--json-out", "x.json"]))
        self.assertIsNone(guard.json_out_from_argv(["guard", "--json-out", "-"]))
        self.assertIsNone(guard.json_out_from_argv(["guard", "--", "--json-out", "x.json"]))
        self.assertEqual(guard.json_out_from_argv(["guard", "--json-out", "a", "--json-out=b"]), "b")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can write a read-only directory")
    def test_unwritable_json_out_fails_before_any_result_line(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "compose.yml").write_text(SAFE_COMPOSE, encoding="utf-8")
            (root / "ro").mkdir()
            (root / "ro").chmod(0o555)
            try:
                p = run_guard("--json-out", "ro/o.json", "compose", "compose.yml", cwd=root)
            finally:
                (root / "ro").chmod(0o755)
            self.assertEqual(p.returncode, 2)
            self.assertNotIn("[guard] Result:", p.stdout)
            self.assertIn("cannot write ro/o.json", p.stderr)

    def test_broken_terraform_json_is_a_json_error(self):
        """Issue #75: a plan JSON that does not parse is reported as a JSON parse error, not a "YAML parse error"."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "plan.json").write_text('{"planned_values": {"root_module": {"a": [1,}}\n', encoding="utf-8")
            p = run_guard("terraform", "plan.json", cwd=root)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            err = next(ln for ln in p.stdout.splitlines() if ln.startswith("[guard] ERROR "))
            self.assertIn("JSON parse error at line 1: ", err)
            self.assertNotIn("extract: YAML parse error", err)
            self.assertIn("[guard]   hint: fix the syntax", p.stdout)

    def test_changed_condition_file_selection_is_stated(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "compose.yml").write_text('services:\n  web:\n    image: nginx\n    ports:\n      - "80:80"\n', encoding="utf-8")
            (root / "w.toml").write_text(
                'schema = "xiryu-guard-waivers/v1"\n[[waiver]]\ntarget = "*"\ncheck = "*"\nreason = "legacy edge proxy until OPS-142"\n', encoding="utf-8")
            (root / "changed.txt").write_text("w.toml\n", encoding="utf-8")
            p = run_guard("--json", "compose", "--waivers", "w.toml", "--changed-files", "changed.txt", ".", cwd=root)
            doc = json.loads(p.stdout)
            self.assertEqual(guard_report_problems(doc), [])
            self.assertIn("selection: every selected unit (--changed-files lists a file that changes the check conditions)",
                          doc["scope"])
            self.assertNotIn("only units touched", doc["scope"])

    def test_stdin_and_checks_subset_are_stated(self):
        p = run_guard("--json", "--from-stdin", "--checks", "compose.healthcheck", "compose",
                      stdin='services:\n  w:\n    image: x\n')
        self.assertEqual(p.returncode, 1, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(guard_report_problems(doc), [])
        self.assertIn("(1 check(s), --checks: 1 of 2)", doc["scope"])
        self.assertIn("selection: one unit read from stdin", doc["scope"])
        self.assertEqual(doc["pack"]["checks"], ["compose.healthcheck"])

    def test_invalid_pack_json_empty_stdout_and_error_document(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "o.json"
            out.write_text("stale", encoding="utf-8")
            p = run_guard("--json", "--json-out", str(out), "nosuchpack", ".", cwd=root)
            self.assertEqual(p.returncode, 2)
            self.assertEqual(p.stdout, "")
            self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
            doc = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(list(doc), TOP_KEYS)
            self.assertEqual((doc["result"], doc["exit_code"], doc["scope"]), ("ERROR", 2, "not a proof (no verdict)"))
            self.assertIn("unknown pack", doc["error"])
            self.assertEqual(guard_report_problems(doc), [])


class GuardAbortJsonOutTest(unittest.TestCase):
    """An abort that is not an XiryuError (exit 2 through xiryu-forge/delegate.py's guard) still replaces --json-out PATH."""

    def test_abort_replaces_an_earlier_report(self):
        import argparse
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "compose.yml").write_text("services:\n  w:\n    image: x\n", encoding="utf-8")
            out = root / "o.json"
            out.write_text('{"schema":"xiryu-guard/v1","result":"PASS"}\n', encoding="utf-8")
            ap = argparse.ArgumentParser()
            guard.add_arguments(ap)
            args = ap.parse_args(["--json-out", str(out), "compose", str(root / "compose.yml")])
            with mock.patch.object(guard, "evaluate_units", side_effect=RuntimeError("boom")), \
                    mock.patch("sys.stdout", new=__import__("io").StringIO()):
                with self.assertRaises(RuntimeError):
                    guard.run_guard_cli(args, version="test")
            doc = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual((doc["result"], doc["exit_code"]), ("ERROR", 2))
            self.assertIn("RuntimeError: boom", doc["error"])
            self.assertEqual(guard_report_problems(doc), [])


class GuardScopeUnitTest(unittest.TestCase):
    """`guard_scope` / `unit_records` on synthetic findings (no solver)."""

    def _pack(self):
        return guard.load_pack("compose")

    def test_no_verdict_statuses_and_waivers_are_counted(self):
        pack = self._pack()
        units = [guard.Unit(n, [], [n]) for n in ("u1", "u2", "u3", "u4")]
        F = guard.Finding
        w = guard.Waiver(1, "u2", "*", "r", None, None, False)
        findings = [
            F("u1", "c", None, "VERIFIED", ""),
            F("u2", "c", None, "WAIVED", "", waiver=w),
            F("u3", "c", None, "INCONCLUSIVE", ""),
            F("u3", "d", None, "VIOLATION", ""),
            F("u4", "*", None, "NOT_APPLICABLE", ""),
            F("u1", "d", None, "NOT_APPLICABLE", ""),
        ]
        recs = guard.unit_records(units, findings, {})
        self.assertEqual([r["outcome"] for r in recs], ["verdict", "verdict", "no_verdict", "not_applicable"])
        scope, unmodeled = guard.guard_scope(pack, pack.checks, recs, findings, excluded=3, skipped=2,
                                             changed_files=None, from_stdin=False)
        for frag in ("2 of 4 selected unit(s) with a verdict", "no verdict: 1 unit(s) (1 INCONCLUSIVE result(s))",
                     "not applicable: 1 unit(s), 1 check result(s) in other units", "skipped: 2 selected file(s)",
                     "excluded: 3 file(s)", "waived: 1 violation(s)"):
            self.assertIn(frag, scope)
        self.assertFalse(scope.startswith("not a proof"))
        self.assertIn("interactions between units", unmodeled)
        self.assertNotIn("; unmodeled: ", scope)

    def test_every_non_verdict_status_and_an_unknown_one_mean_no_verdict(self):
        pack = self._pack()
        for status in (*NO_VERDICT, "SOMETHING NEW"):
            with self.subTest(status=status):
                units = [guard.Unit("u", [], ["u"])]
                findings = [guard.Finding("u", "a", None, "VERIFIED", ""), guard.Finding("u", "b", None, status, "")]
                recs = guard.unit_records(units, findings, {})
                self.assertEqual(recs[0]["outcome"], "no_verdict")
                scope, _ = guard.guard_scope(pack, pack.checks, recs, findings, excluded=0, skipped=0,
                                             changed_files=None, from_stdin=False)
                self.assertTrue(scope.startswith("not a proof"), scope)
                self.assertIn(f"no verdict: 1 unit(s) (1 {status} result(s))", scope)

    def test_a_unit_without_any_result_has_no_verdict(self):
        recs = guard.unit_records([guard.Unit("u", [], ["u"])], [], {})
        self.assertEqual((recs[0]["outcome"], recs[0]["exit_code"]), ("no_verdict", 2))
        pack = self._pack()
        scope, _ = guard.guard_scope(pack, pack.checks, recs, [], excluded=0, skipped=0, changed_files=None,
                                     from_stdin=False)
        self.assertTrue(scope.startswith("not a proof (no unit has a verdict)"))


@requires_cadical
@requires_kernel
class NativeGuardJsonTest(unittest.TestCase):
    """Native and Python configuration checks produce the same JSON."""

    def test_native_guard_json_parity(self):
        from test_domain_agent_output import _native_xiryu

        exe = _native_xiryu()
        args = ["guard", "--json", "compose", "examples/guard/compose_unsafe", "examples/guard/compose_safe"]
        env = dict(os.environ)
        if cadical_path():
            env.setdefault("XIRYU_CADICAL", cadical_path() or "")
        nat = subprocess.run([str(exe), *args], cwd=REPO, capture_output=True, text=True, encoding="utf-8",
                             timeout=300, env=env)
        py = run_guard(*args[1:], native=False)
        self.assertEqual((nat.returncode, py.returncode), (1, 1), nat.stderr + py.stderr)
        norm = lambda s: TIMING.sub("in Xs", s)  # noqa: E731
        self.assertEqual(norm(nat.stdout), norm(py.stdout))
        self.assertEqual(guard_report_problems(json.loads(nat.stdout)), [])


if __name__ == "__main__":
    unittest.main()
