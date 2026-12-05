"""Tests for live-gated domain DSLs, B1-B5 invariants, self-calibration, and `domain new`."""
from __future__ import annotations

import contextlib
import hashlib
import io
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
A tiny threshold DSL (`limit N`, `val N`). Bounded 0-step check.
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

SEMANTIC_MUTANTS = {{
    "M1-always-safe": "ignore property condition",
    "M2-off-by-one": "treat > as >=",
    "M3-no-range-check": "skip 0..5 range check",
}}

def evaluate(text: str, mutant: str | None = None) -> dict:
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
    if lim is None or val is None:
        raise ValueError("missing limit or val")
    if mutant != "M3-no-range-check" and (not (0 <= lim <= 5) or not (0 <= val <= 5)):
        raise ValueError("need 0 <= limit, val <= 5")
    if mutant == "M1-always-safe":
        return {{"status": "VERIFIED"}}
    if mutant == "M2-off-by-one":
        return {{"status": "VIOLATION" if val >= lim else "VERIFIED"}}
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
    def test_no_gate_receipt_shipped_and_static_status_is_readiness_only(self):
        self.assertFalse((APPROVAL_DIR / ".gate.json").exists())
        st, reason = domain_engine.check_domain_structure("approval_flow")
        self.assertEqual(st, "READY", reason)

        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            self.assertEqual(domain_engine.check_domain_structure("missing", domains)[0], "MISSING")
            d = _copy_approval(domains, "broken")
            (d / "faults.py").unlink()
            self.assertEqual(domain_engine.check_domain_structure("broken", domains)[0], "INVALID")

    def test_independence_ast_and_shared_regex_heuristic(self):
        self.assertEqual(domain_engine.check_independence(APPROVAL_DIR), [])
        # Shipped reference.py must stay completely free of `import re`.
        self.assertNotIn("import re", (APPROVAL_DIR / "reference.py").read_text(encoding="utf-8"))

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

            d3 = _copy_approval(domains, "shared_regex")
            ref3 = d3 / "reference.py"
            ref3.write_text(
                'import re\n_COPY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")\n'
                + ref3.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            errs3 = domain_engine.check_independence(d3)
            self.assertTrue(any("heuristic" in e and "regex" in e for e in errs3), errs3)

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

    def test_cli_refuses_missing_domain_and_bad_flags(self):
        proc = run_cli("domain", "verify", "no_such_domain", str(EX_DIR / "safe_workflow.aflow"))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("[xiryu] ERROR:", proc.stderr)

        proc2 = run_cli("check", "--domain", "no_such_domain", str(EX_DIR / "safe_workflow.aflow"))
        self.assertEqual(proc2.returncode, 2)
        self.assertIn("[xiryu] ERROR:", proc2.stderr)

        proc3 = run_cli("check", "--emit-xry", "/tmp/out.xry", str(REPO / "examples/poc_rbac/policy.xry"))
        self.assertEqual(proc3.returncode, 2)
        self.assertIn("--emit-xry requires --domain", proc3.stderr)

        proc4 = run_cli("domain", "check", "approval_flow", "--case", "bad")
        self.assertEqual(proc4.returncode, 2)
        self.assertIn("SEED:INDEX", proc4.stderr)


@requires_cadical
@requires_kernel
class DomainGateIntegrationTest(unittest.TestCase):
    def test_shipped_approval_flow_live_gate_verify_and_check_cli(self):
        lst = run_cli("domain", "list")
        self.assertEqual(lst.returncode, 0, lst.stdout + lst.stderr)
        self.assertIn("approval_flow: READY", lst.stdout)

        safe = EX_DIR / "safe_workflow.aflow"
        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        vac = EX_DIR / "vacuous_assumption.aflow"

        with tempfile.TemporaryDirectory() as td:
            emitted = Path(td) / "lowered.xry"
            p_ok = run_cli("domain", "verify", "approval_flow", str(safe), "--emit-xry", str(emitted))
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            self.assertEqual(result_line(p_ok.stdout), "VERIFIED")
            self.assertIn("Live gate PASSED: approval_flow", p_ok.stderr)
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

        # Passing --auto-steps on a mode bmc domain exits 2 cleanly (never silently verified).
        p_auto = run_cli("domain", "verify", "approval_flow", str(safe), "--auto-steps")
        self.assertEqual(p_auto.returncode, 2)
        self.assertIn("--auto-steps", p_auto.stderr)

        # Multi-file check --domain runs gate once and returns worst exit code (1).
        p_multi = run_cli("check", "--domain", "approval_flow", str(safe), str(unsafe))
        self.assertEqual(p_multi.returncode, 1, p_multi.stdout + p_multi.stderr)

    def test_b1_forged_gate_receipt_and_tampered_translator_always_refused(self):
        # B1 regression: sabotaging translator.py and forging `.gate.json` with valid SHA-256 hashes
        # MUST NOT allow verification to succeed (live gate catches sabotage and refuses with exit 2 / XiryuError).
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            d = _copy_approval(domains, "tampered_flow")
            tp = d / "translator.py"
            src = tp.read_text(encoding="utf-8")
            sabotaged = src.replace(
                'lines.append(f"forbid wf_state==st_{st}")',
                'lines.append("forbid false")',
            )
            self.assertNotEqual(src, sabotaged)
            tp.write_text(sabotaged, encoding="utf-8")

            # Forge a .gate.json with matching SHA-256 of every tampered file.
            hashes = {}
            for p in sorted(d.rglob("*")):
                if p.is_file() and "__pycache__" not in p.parts:
                    hashes[p.relative_to(d).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
            forged = {
                "domain": "tampered_flow",
                "status": "PASSED",
                "count": 200,
                "seed": 2026,
                "verdict_counts": {"VERIFIED": 150, "VIOLATION": 50},
                "faults": {f"F{i}": {"detected": True, "mismatches": 1} for i in range(3)},
                "files_sha256": hashes,
            }
            (d / ".gate.json").write_text(json.dumps(forged), encoding="utf-8")

            with self.assertRaises(XiryuError) as cm:
                domain_engine.verify_domain_spec(
                    "tampered_flow", EX_DIR / "unsafe_pay_without_approval.aflow", domains_dir=domains
                )
            self.assertIn("failed live acceptance gate", str(cm.exception))

    def test_b2_b3_gate_fresh_seeds_all_18_faults_and_59_semantic_mutants(self):
        ok1, rep1 = domain_engine.run_domain_gate("approval_flow", count=150, seed=2026, fresh_count=100, quiet=True)
        self.assertTrue(ok1, rep1)
        self.assertNotEqual(rep1["seed"], rep1["fresh_seed"])
        self.assertEqual(rep1["total_generated"], 250)
        self.assertEqual(len(rep1["examples"]), 15)
        self.assertEqual(len(rep1["sufficiency"]), 59)
        for mn, smeta in rep1["sufficiency"].items():
            self.assertTrue(smeta["sufficient"], f"{mn}: {smeta}")
            self.assertGreaterEqual(smeta["hits"], 3, f"{mn}: {smeta}")
        self.assertEqual(len(rep1["faults"]), 18)
        for fname, fmeta in rep1["faults"].items():
            self.assertTrue(fmeta["detected"], fname)
            self.assertGreater(fmeta["gen_mismatches"], 0, f"{fname} must be caught by generator.py too")

        ok2, rep2 = domain_engine.run_domain_gate("approval_flow", count=50, seed=2026, fresh_count=25, quiet=True)
        self.assertTrue(ok2, rep2)
        self.assertNotEqual(rep1["fresh_seed"], rep2["fresh_seed"])

    def test_gate_self_calibrates_against_translator_and_fault_defects(self):
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            # 1. Injecting a semantic translator bug fails baseline differential with verdict_mismatch.
            buggy_dir = _copy_approval(domains, "buggy_flow")
            tp = buggy_dir / "translator.py"
            tp.write_text(
                tp.read_text(encoding="utf-8").replace(
                    'for f in spec.flags:\n        lines.append(f"init not flg_{f}")',
                    "for f in []:\n        lines.append(f)",
                ),
                encoding="utf-8",
            )
            ok_bug, rep_bug = domain_engine.run_domain_gate(
                "buggy_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_bug, rep_bug)
            self.assertEqual(rep_bug.get("failure_kind"), "verdict_mismatch", rep_bug)

            # 2. Adding an ineffective fault (missed by suite) makes the gate FAIL with fault_missed.
            weak_faults_dir = _copy_approval(domains, "missed_fault_flow")
            faults_p = weak_faults_dir / "faults.py"
            faults_p.write_text(
                faults_p.read_text(encoding="utf-8")
                + '\nFAULTS["F_NOOP"] = ("comment-like no-op", [(\'_CLAUSE_KEYWORDS = ("when"\', \'# noop\\n_CLAUSE_KEYWORDS = ("when"\')])\n',
                encoding="utf-8",
            )
            ok_weak, rep_weak = domain_engine.run_domain_gate(
                "missed_fault_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_weak, rep_weak)
            self.assertEqual(rep_weak.get("failure_kind"), "fault_missed", rep_weak)
            self.assertIn("F_NOOP", rep_weak.get("reason", ""))

            # 3. A faults.py pattern matching 0 times fails with fault_maintenance, not fault_missed.
            stale_faults_dir = _copy_approval(domains, "stale_fault_flow")
            sfp = stale_faults_dir / "faults.py"
            sfp.write_text(
                sfp.read_text(encoding="utf-8")
                + '\nFAULTS["F_STALE"] = ("stale pattern", [("__NONEXISTENT_SENTINEL__", "x")])\n',
                encoding="utf-8",
            )
            ok_stale, rep_stale = domain_engine.run_domain_gate(
                "stale_fault_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_stale, rep_stale)
            self.assertEqual(rep_stale.get("failure_kind"), "fault_maintenance", rep_stale)
            self.assertIn("F_STALE", rep_stale.get("reason", ""))

            # 4. Dropping below MIN_FAULTS fails with fault_maintenance.
            few_faults_dir = _copy_approval(domains, "few_faults_flow")
            (few_faults_dir / "faults.py").write_text(
                'FAULTS = {"F1": ("only one", [(\'f"steps {spec.horizon}",\', \'f"steps {max(0, spec.horizon - 1)}",\')])}\n',
                encoding="utf-8",
            )
            ok_few, rep_few = domain_engine.run_domain_gate(
                "few_faults_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_few, rep_few)
            self.assertEqual(rep_few.get("failure_kind"), "fault_maintenance", rep_few)

            # 5. C1 calibration: removing reset coverage fails with corpus_insufficient and names M05-tr-drop-reset.
            no_reset_dir = _copy_approval(domains, "no_reset_flow")
            gen_src = (no_reset_dir / "generator.py").read_text(encoding="utf-8")
            (no_reset_dir / "generator.py").write_text(
                gen_src.replace('lines.append("reset " + ", ".join(reset_c))', "pass")
                .replace("mod == 3", "False")
                .replace("mod == 5", "False")
                .replace("reset hops", ""),
                encoding="utf-8",
            )
            ex_dir = no_reset_dir / "examples"
            (ex_dir / "repro_reset_required.aflow").unlink()
            man = json.loads((ex_dir / "manifest.json").read_text(encoding="utf-8"))
            man.pop("repro_reset_required.aflow", None)
            (ex_dir / "manifest.json").write_text(json.dumps(man, indent=2), encoding="utf-8")
            ok_no_rst, rep_no_rst = domain_engine.run_domain_gate(
                "no_reset_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_no_rst, rep_no_rst)
            self.assertEqual(rep_no_rst.get("failure_kind"), "corpus_insufficient", rep_no_rst)
            self.assertIn("M05-tr-drop-reset", rep_no_rst.get("reason", ""))

    def test_unlisted_translator_bugs_caught_by_verdict_mismatch(self):
        unlisted_bugs = [
            (
                "U1-pos-multi-clear-drop-last",
                '            for f in tr.clears:\n                eff_parts.append(f"not next.flg_{f}")',
                '            for f in (tr.clears[:-1] if len(tr.clears) > 1 else tr.clears):\n                eff_parts.append(f"not next.flg_{f}")',
            ),
            (
                "U2-ctx-rb-flag-skip-initial",
                '        lhs = f"wf_state==st_{target}" if kind == "state" else f"flg_{target}"\n        lines.append(f"forbid {lhs} and not flg_{req_flag}")',
                '        lhs = f"wf_state==st_{target}" if kind == "state" else f"flg_{target}"\n        extra = f" and not wf_state==st_{spec.initial}" if kind == "flag" else ""\n        lines.append(f"forbid {lhs} and not flg_{req_flag}{extra}")',
            ),
            (
                "U3-pos-set-drop-last",
                '            for f in tr.sets:\n                eff_parts.append(f"next.flg_{f}")',
                '            for f in (tr.sets[:-1] if len(tr.sets) > 1 else tr.sets):\n                eff_parts.append(f"next.flg_{f}")',
            ),
            (
                "U4-pos-reset-drop-last",
                '            for c in tr.resets:\n                eff_parts.append(f"next.cnt_{c} == 0")',
                '            for c in (tr.resets[:-1] if len(tr.resets) > 1 else tr.resets):\n                eff_parts.append(f"next.cnt_{c} == 0")',
            ),
            (
                "U5-ctx-ff-skip-in-initial",
                '    for fl, g in spec.forbid_flags:\n        if g:\n            lines.append(f"forbid flg_{fl} and ({_xry_guard(g)})")\n        else:\n            lines.append(f"forbid flg_{fl}")',
                '    for fl, g in spec.forbid_flags:\n        if g:\n            lines.append(f"forbid flg_{fl} and ({_xry_guard(g)}) and not wf_state==st_{spec.initial}")\n        else:\n            lines.append(f"forbid flg_{fl} and not wf_state==st_{spec.initial}")',
            ),
            (
                "U6-ctx-tr-disable-self-loop",
                '            if (tr.role, tr.name) in denied_pairs:\n                lines.append(f"action act_{tr.name}: false => true")\n                continue',
                '            if (tr.role, tr.name) in denied_pairs or tr.src == tr.dst:\n                lines.append(f"action act_{tr.name}: false => true")\n                continue',
            ),
            (
                "U7-val-cmp-flip-at-zero",
                '    op_str = atom.op\n    return f"cnt_{atom.name} {op_str} {atom.rhs}"',
                '    op_str = atom.op\n    if op_str == "==":\n        return f"cnt_{atom.name} > 0 and cnt_{atom.name} == {atom.rhs}"\n    return f"cnt_{atom.name} {op_str} {atom.rhs}"',
            ),
            (
                "U8-init-counter-omitted",
                '    for cname in spec.counters:\n        lines.append(f"init cnt_{cname}==0")',
                '    for cname in []:\n        lines.append(f"init cnt_{cname}==0")',
            ),
        ]
        orig_src = (APPROVAL_DIR / "translator.py").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            for bname, old, new in unlisted_bugs:
                self.assertEqual(orig_src.count(old), 1, bname)
                d = _copy_approval(domains, f"bug_{bname.lower().replace('-', '_')}")
                (d / "translator.py").write_text(orig_src.replace(old, new, 1), encoding="utf-8")
                ok, rep = domain_engine.run_domain_gate(
                    d.name, count=100, seed=2026, fresh_count=50, domains_dir=domains, quiet=True
                )
                self.assertFalse(ok, f"{bname} unexpectedly passed gate")
                self.assertEqual(
                    rep.get("failure_kind"),
                    "verdict_mismatch",
                    f"{bname} failed for wrong kind: {rep}",
                )
                reason = rep.get("reason", "")
                self.assertIn("oracle=", reason, f"{bname} failed for unexpected reason: {reason}")
                self.assertNotIn("pattern matched", reason, bname)

    def test_domain_new_prints_warning_runs_gate_and_enforces_result(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            domains = tmp / "domains"
            req = tmp / "requirements.md"
            req.write_text("# Threshold domain\nEnsure val <= limit.\n", encoding="utf-8")

            good_llm = _make_fake_llm(tmp, _mini_domain_bundle(translator_bug=False))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = domain_forge.forge_domain(
                    "mini_ok", req, good_llm, count=50, seed=7, fresh_count=25, domains_dir=domains
                )
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertIn("without sandboxing", buf.getvalue())
            res = domain_engine.verify_domain_spec(
                "mini_ok",
                domains / "mini_ok" / "examples" / "ok.mini",
                domains_dir=domains,
                live_count=50,
                live_fresh_count=25,
            )
            self.assertEqual(res.status, "VERIFIED")

            bad_llm = _make_fake_llm(tmp, _mini_domain_bundle(translator_bug=True))
            buf_bad = io.StringIO()
            with contextlib.redirect_stdout(buf_bad):
                rc_bad = domain_forge.forge_domain(
                    "mini_bad", req, bad_llm, count=50, seed=7, fresh_count=25, domains_dir=domains
                )
            self.assertEqual(rc_bad, 1, buf_bad.getvalue())
            self.assertIn("without sandboxing", buf_bad.getvalue())
            with self.assertRaises(XiryuError):
                domain_engine.verify_domain_spec(
                    "mini_bad",
                    domains / "mini_bad" / "examples" / "ok.mini",
                    domains_dir=domains,
                    live_count=50,
                    live_fresh_count=25,
                )


if __name__ == "__main__":
    unittest.main()
