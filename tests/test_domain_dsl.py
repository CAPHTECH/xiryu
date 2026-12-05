"""Tests for domain DSLs, acceptance gate enforcement, self-calibration, and `domain new`."""
from __future__ import annotations

import json
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, requires_cadical, requires_kernel, result_line, run_cli

import domain_engine
import domain_forge
from runner import XiryuError

APPROVAL_DIR = REPO / "domains" / "approval_flow"
EX_DIR = APPROVAL_DIR / "examples"


def _copy_approval(tmp_domains: Path, name: str = "approval_copy") -> Path:
    dest = tmp_domains / name
    shutil.copytree(APPROVAL_DIR, dest, ignore=shutil.ignore_patterns("__pycache__", ".gate.json"))
    return dest


def _make_fake_llm(tmp: Path, stdout_text: str, exit_code: int = 0) -> str:
    out_file = tmp / "llm_bundle.txt"
    out_file.write_text(stdout_text, encoding="utf-8")
    script = tmp / "fake_domain_llm.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"cat > '{tmp}/prompt.txt'\n"
        f"cat '{out_file}'\n"
        "echo 'fake domain llm stderr' >&2\n"
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def _mini_domain_bundle(translator_bug: bool = False) -> str:
    extra_trans = "true" if translator_bug else "gt"
    return f"""=== FILE: spec.md ===
# Mini Gate Domain
A tiny threshold DSL (`limit N`, `val N`, `check`).
=== END ===
=== FILE: translator.py ===
from __future__ import annotations

def translate(text: str) -> str:
    lim = None
    val = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("limit "):
            lim = int(line[6:].strip())
        elif line.startswith("val "):
            val = int(line[4:].strip())
        else:
            raise ValueError(f"bad line: {{line!r}}")
    if lim is None or val is None or not (0 <= lim <= 5) or not (0 <= val <= 5):
        raise ValueError("need 0 <= limit, val <= 5")
    cond = "{extra_trans}" if "{extra_trans}" == "true" else f"v > {{lim}}"
    return "\\n".join([
        "mode bmc",
        "steps 0",
        "int v 0..5",
        f"init v=={{val}}",
        f"forbid {{cond}}",
    ]) + "\\n"
=== END ===
=== FILE: reference.py ===
from __future__ import annotations

def evaluate(text: str) -> dict:
    lim = None
    val = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("limit "):
            lim = int(line[6:].strip())
        elif line.startswith("val "):
            val = int(line[4:].strip())
        else:
            raise ValueError(f"bad line: {{line!r}}")
    if lim is None or val is None or not (0 <= lim <= 5) or not (0 <= val <= 5):
        raise ValueError("need 0 <= limit, val <= 5")
    return {{"status": "VIOLATION" if val > lim else "VERIFIED"}}
=== END ===
=== FILE: generator.py ===
from __future__ import annotations
import random

def generate(seed: int, index: int):
    rng = random.Random((seed << 16) ^ index)
    if index % 10 == 9:
        return "limit 9\\nval 1\\n", {{"kind": "invalid"}}
    lim = rng.randint(0, 5)
    val = rng.randint(0, 5)
    return f"limit {{lim}}\\nval {{val}}\\n", {{"kind": "valid"}}
=== END ===
=== FILE: faults.py ===
FAULTS = {{
    "F1-off-by-one": (
        "uses >= instead of >",
        [('f"v > {{lim}}"', 'f"v >= {{lim}}"')],
    ),
    "F2-always-safe": (
        "replaces forbid condition with false",
        [('f"v > {{lim}}"', '"false"')],
    ),
    "F3-accept-out-of-range": (
        "accepts val up to 5 without upper bound check on lim",
        [("if lim is None or val is None or not (0 <= lim <= 5) or not (0 <= val <= 5):", "if lim is None or val is None:")],
    ),
}}
=== END ===
=== FILE: examples/manifest.json ===
{{
  "ok.mini": {{"expected": "VERIFIED", "description": "val <= limit"}},
  "bad.mini": {{"expected": "VIOLATION", "description": "val > limit"}}
}}
=== END ===
=== FILE: examples/ok.mini ===
limit 3
val 2
=== END ===
=== FILE: examples/bad.mini ===
limit 2
val 4
=== END ===
"""


class DomainGateUnitTest(unittest.TestCase):
    def test_gate_status_missing_unverified_and_stale(self):
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            st, _, _ = domain_engine.check_gate_status("missing_dom", domains)
            self.assertEqual(st, "MISSING")

            d = _copy_approval(domains, "unverified_dom")
            st, reason, _ = domain_engine.check_gate_status("unverified_dom", domains)
            self.assertEqual(st, "UNVERIFIED", reason)

            with self.assertRaises(XiryuError):
                domain_engine.verify_domain_spec("unverified_dom", EX_DIR / "safe_workflow.aflow", domains)

            # Craft a receipt matching current hashes, then mutate translator.py -> STALE
            hashes = domain_engine.compute_domain_hashes(d)
            receipt = {
                "domain": "unverified_dom",
                "status": "PASSED",
                "count": 60,
                "seed": 2026,
                "examples": {"safe_workflow.aflow": "VERIFIED"},
                "verdict_counts": {"VERIFIED": 30, "VIOLATION": 30},
                "faults": {
                    f"F{i}": {"description": "d", "detected": True, "mismatches": 1}
                    for i in range(3)
                },
                "files_sha256": hashes,
            }
            (d / ".gate.json").write_text(json.dumps(receipt), encoding="utf-8")
            st, _, _ = domain_engine.check_gate_status("unverified_dom", domains)
            self.assertEqual(st, "ACCEPTED")

            (d / "translator.py").write_text(
                (d / "translator.py").read_text(encoding="utf-8") + "\n# edited\n",
                encoding="utf-8",
            )
            st, _, _ = domain_engine.check_gate_status("unverified_dom", domains)
            self.assertEqual(st, "STALE")
            with self.assertRaises(XiryuError):
                domain_engine.verify_domain_spec("unverified_dom", EX_DIR / "safe_workflow.aflow", domains)

    def test_independence_ast_checks(self):
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            d = _copy_approval(domains, "bad_ref")
            ref_p = d / "reference.py"
            ref_p.write_text("import translator\n" + ref_p.read_text(encoding="utf-8"), encoding="utf-8")
            errs = domain_engine.check_independence(d)
            self.assertTrue(any("translator" in e for e in errs), errs)

            d2 = _copy_approval(domains, "bad_eval")
            ref2 = d2 / "reference.py"
            ref2.write_text(
                ref2.read_text(encoding="utf-8") + "\ndef _cheat(x):\n    return eval(x)\n",
                encoding="utf-8",
            )
            errs2 = domain_engine.check_independence(d2)
            self.assertTrue(any("eval" in e for e in errs2), errs2)

    def test_bundle_parser_and_forge_error_contracts(self):
        with self.assertRaises(XiryuError):
            domain_forge.parse_domain_bundle("no file markers here")
        with self.assertRaises(XiryuError):
            domain_forge.parse_domain_bundle("=== FILE: ../escape.py ===\nx\n=== END ===\n")
        with self.assertRaises(XiryuError):
            domain_forge.parse_domain_bundle("=== FILE: spec.md ===\nhi\n=== END ===\n")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            req = tmp / "req.md"
            req.write_text("# req\n", encoding="utf-8")
            llm_fail = _make_fake_llm(tmp, _mini_domain_bundle(), exit_code=2)
            with self.assertRaises(XiryuError):
                domain_forge.forge_domain("mini_fail", req, llm_fail, count=50, domains_dir=tmp / "doms")

    def test_cli_refuses_unaccepted_domain_and_bad_flags(self):
        proc = run_cli("domain", "verify", "no_such_domain", str(EX_DIR / "safe_workflow.aflow"))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("[xiryu] ERROR:", proc.stderr)

        proc2 = run_cli("check", "--domain", "no_such_domain", str(EX_DIR / "safe_workflow.aflow"))
        self.assertEqual(proc2.returncode, 2)
        self.assertIn("[xiryu] ERROR:", proc2.stderr)

        proc3 = run_cli("check", "--emit-xry", "/tmp/out.xry", str(REPO / "examples/poc_rbac/policy.xry"))
        self.assertEqual(proc3.returncode, 2)
        self.assertIn("--emit-xry requires --domain", proc3.stderr)


@requires_cadical
@requires_kernel
class DomainGateIntegrationTest(unittest.TestCase):
    def test_shipped_approval_flow_verify_and_check_cli(self):
        # Shipped `approval_flow` must be ACCEPTED and verify examples identically via both commands.
        lst = run_cli("domain", "list")
        self.assertEqual(lst.returncode, 0, lst.stdout + lst.stderr)
        self.assertIn("approval_flow: ACCEPTED", lst.stdout)

        safe = EX_DIR / "safe_workflow.aflow"
        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        vac = EX_DIR / "vacuous_assumption.aflow"

        with tempfile.TemporaryDirectory() as td:
            emitted = Path(td) / "lowered.xry"
            p_ok = run_cli("domain", "verify", "approval_flow", str(safe), "--emit-xry", str(emitted))
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            self.assertEqual(result_line(p_ok.stdout), "VERIFIED")
            self.assertTrue(emitted.is_file())
            p_raw = run_cli("check", str(emitted))
            self.assertEqual(p_raw.returncode, 0, p_raw.stdout + p_raw.stderr)
            self.assertEqual(result_line(p_raw.stdout), "VERIFIED")

        p_viol = run_cli("check", "--domain", "approval_flow", str(unsafe))
        self.assertEqual(p_viol.returncode, 1, p_viol.stdout + p_viol.stderr)
        self.assertEqual(result_line(p_viol.stdout), "VIOLATION")
        self.assertIn("Counterexample Trace:", p_viol.stdout)

        p_vac = run_cli("domain", "verify", "approval_flow", str(vac))
        self.assertEqual(p_vac.returncode, 3, p_vac.stdout + p_vac.stderr)
        self.assertEqual(result_line(p_vac.stdout), "VACUOUS")

        # Multi-file check --domain takes the worst exit code (max of 0 and 1 -> 1)
        p_multi = run_cli("check", "--domain", "approval_flow", str(safe), str(unsafe))
        self.assertEqual(p_multi.returncode, 1, p_multi.stdout + p_multi.stderr)

    def test_gate_passes_and_self_calibrates_against_translator_and_fault_defects(self):
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            # 1. Clean copy passes gate at count=60 and writes .gate.json
            clean_dir = _copy_approval(domains, "clean_flow")
            ok, rep = domain_engine.run_domain_gate(
                "clean_flow", count=60, seed=2026, domains_dir=domains, quiet=True
            )
            self.assertTrue(ok, rep)
            self.assertTrue((clean_dir / ".gate.json").is_file())
            self.assertEqual(domain_engine.check_gate_status("clean_flow", domains)[0], "ACCEPTED")

            # 2. Calibrate: injecting a bug into translator.py makes the gate FAIL and removes receipt
            buggy_dir = _copy_approval(domains, "buggy_flow")
            shutil.copy2(clean_dir / ".gate.json", buggy_dir / ".gate.json")
            src = (buggy_dir / "translator.py").read_text(encoding="utf-8")
            (buggy_dir / "translator.py").write_text(
                src.replace(
                    'f"steps {spec.horizon}",',
                    'f"steps {max(0, spec.horizon - 1)}",',
                ),
                encoding="utf-8",
            )
            ok_bug, rep_bug = domain_engine.run_domain_gate(
                "buggy_flow", count=60, seed=2026, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_bug, rep_bug)
            self.assertFalse((buggy_dir / ".gate.json").exists())

            # 3. Calibrate: adding an ineffective fault (missed by suite) makes the gate FAIL
            weak_faults_dir = _copy_approval(domains, "missed_fault_flow")
            faults_p = weak_faults_dir / "faults.py"
            faults_p.write_text(
                faults_p.read_text(encoding="utf-8")
                + '\nFAULTS["F_NOOP"] = ("comment-like no-op", [(\'_CLAUSE_KEYWORDS = ("when"\', \'# noop\\n_CLAUSE_KEYWORDS = ("when"\')])\n',
                encoding="utf-8",
            )
            ok_weak, rep_weak = domain_engine.run_domain_gate(
                "missed_fault_flow", count=60, seed=2026, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_weak, rep_weak)
            self.assertIn("F_NOOP", rep_weak.get("reason", ""))

            # 4. Calibrate: dropping below MIN_FAULTS makes the gate FAIL
            few_faults_dir = _copy_approval(domains, "few_faults_flow")
            (few_faults_dir / "faults.py").write_text(
                'FAULTS = {"F1": ("only one", [(\'f"steps {spec.horizon}",\', \'f"steps {max(0, spec.horizon - 1)}",\')])}\n',
                encoding="utf-8",
            )
            ok_few, rep_few = domain_engine.run_domain_gate(
                "few_faults_flow", count=60, seed=2026, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_few, rep_few)

    def test_domain_new_with_fake_llm_good_and_bad(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            domains = tmp / "domains"
            req = tmp / "requirements.md"
            req.write_text("# Threshold domain\nEnsure val <= limit.\n", encoding="utf-8")

            good_llm = _make_fake_llm(tmp, _mini_domain_bundle(translator_bug=False))
            rc = domain_forge.forge_domain(
                "mini_ok", req, good_llm, count=50, seed=7, domains_dir=domains
            )
            self.assertEqual(rc, 0)
            self.assertEqual(domain_engine.check_gate_status("mini_ok", domains)[0], "ACCEPTED")
            ok_ex = domains / "mini_ok" / "examples" / "ok.mini"
            res = domain_engine.verify_domain_spec("mini_ok", ok_ex, domains_dir=domains)
            self.assertEqual(res.status, "VERIFIED")

            bad_llm = _make_fake_llm(tmp, _mini_domain_bundle(translator_bug=True))
            rc_bad = domain_forge.forge_domain(
                "mini_bad", req, bad_llm, count=50, seed=7, domains_dir=domains
            )
            self.assertEqual(rc_bad, 1)
            self.assertEqual(domain_engine.check_gate_status("mini_bad", domains)[0], "UNVERIFIED")
            with self.assertRaises(XiryuError):
                domain_engine.verify_domain_spec(
                    "mini_bad", domains / "mini_bad" / "examples" / "ok.mini", domains_dir=domains
                )


if __name__ == "__main__":
    unittest.main()
