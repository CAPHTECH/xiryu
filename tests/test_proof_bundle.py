"""Issue #199: opt-in BMC UNSAT proof bundle export and relocated solver-free kernel recheck.

Verifies:
* Explicit opt-in `--proof-bundle DIR`: writes exact root spec bytes, resolved `include`
  dependencies, all `bmc@0..=bmc@N` DIMACS CNF + DRAT proofs, and atomic `manifest.json`
  (`schema: "xiryu-proof-bundle/v1"`). Normal `check` writes no bundle.
* Relocated solver-free recheck (`--recheck-bundle --manifest-sha256 HEX`): succeeds
  from an unrelated working directory with empty `PATH` and broken `XIRYU_CADICAL`,
  invoking only `xiryu-kernel` (exits 0 human and `--json --evidence`, incl. `steps 0`).
* Human `[xiryu] Scope: ...; unmodeled: ...` final-line contract and JSON `scope`/`unmodeled`
  honesty invariants across `VERIFIED`, `REJECTED`, and `ERROR` / `SPEC ERROR`.
* Optional `[SPEC.xry]` live input + resolved `include` check parses `.xry` (`mode bmc`,
  matching `steps`) and fails closed (exit 2) on syntax error, mode/steps mismatch, or drift.
* Honest `#196` `xiryu-evidence/v1` metadata (`surface: "core_xry_proof_bundle"`,
  `cnf_encoding.status == "not_run"`, `solver_trusted == False`, `solver.status == "not_run"`
  on pre-kernel errors vs `"failed"` on kernel errors, explicit non-claims incl. non-vacuity).
* Non-`VERIFIED` outcomes (`VIOLATION`, `VACUOUS`, `REJECTED`, `SPEC ERROR`) never leave
  a completed `manifest.json` and preserve their normal exit codes.
* Duplicate JSON keys, unreferenced files/directories, `--proof-bundle ""`, `--json-out`
  overlapping `--proof-bundle`, symlinks, leftover `.tmp`, `complete: false`, missing/duplicate
  obligations, path traversal, domain-only/bad flag combinations, stale `--json-out` cleanup
  on missing positional refusal, and `delegate.py` invocations all fail closed with exit 2.
* Re-hashed manifest whose DRAT proof is invalid/swapped returns kernel `REJECTED` (exit 4)
  with accurate `obligations_checked`.
"""
from __future__ import annotations

import hashlib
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

from helpers import (
    KERNEL_BIN,
    REPO,
    make_python_exe,
    requires_cadical,
    requires_kernel,
    run_cli,
    run_xiryu,
)
from test_agent_output import SCOPE_RE, assert_scope_honest

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / ("xiryu.exe" if os.name == "nt" else "xiryu")

MAIN_WITH_INCLUDE_XRY = """mode bmc
steps 2
include sub/vars.xry
init count == 0
action step: count < 2 => next.count == count + 1
forbid count > 2
"""

SUB_VARS_XRY = """int count 0..3
"""

STEPS_ZERO_XRY = """mode bmc
steps 0
var ok
init ok
invariant ok
"""

VIOLATION_BMC_XRY = """mode bmc
steps 2
var bad
init not bad
action trip: not bad => next.bad
forbid bad
"""

VACUOUS_BMC_XRY = """mode bmc
steps 1
var x
init x and not x
action stay: x => next.x
forbid x
"""

INDUCTION_XRY = """mode induction
steps 0
var ok
init ok
action keep: ok => next.ok
invariant ok
"""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@requires_cadical
@requires_kernel
class ProofBundleTest(unittest.TestCase):
    def _clean_recheck_env(self, kernel_path: Path | None = None) -> dict[str, str]:
        env = {
            "PATH": "",
            "XIRYU_CADICAL": "/nonexistent/cadical",
        }
        if kernel_path is not None:
            env["XIRYU_KERNEL"] = str(kernel_path)
        return env

    def _run_raw_xiryu(
        self,
        args: list[str],
        cwd: Path,
        env: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(XIRYU_BIN), *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    def _assert_human_scope_last(self, stdout: str, status: str) -> None:
        lines = stdout.splitlines()
        self.assertGreaterEqual(len(lines), 2, stdout)
        scope_matches = [SCOPE_RE.match(ln) for ln in lines if ln.startswith("[xiryu] Scope:")]
        self.assertEqual(len(scope_matches), 1, stdout)
        last_m = SCOPE_RE.match(lines[-1])
        self.assertIsNotNone(last_m, f"Scope line must be final line, got: {lines[-1]!r}\nFull:\n{stdout}")
        assert last_m is not None
        scope, unmodeled = last_m.groups()
        assert_scope_honest(self, status, "bmc", "bmc", scope, unmodeled)

    def test_opt_in_export_relocated_solver_free_recheck_and_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            spec_dir = t / "src"
            (spec_dir / "sub").mkdir(parents=True)
            (spec_dir / "sub" / "vars.xry").write_text(SUB_VARS_XRY, encoding="utf-8")
            main_spec = spec_dir / "main.xry"
            main_spec.write_text(MAIN_WITH_INCLUDE_XRY, encoding="utf-8")

            # Normal check writes no bundle and keeps xiryu-check/v1 clean.
            plain_json = run_xiryu("check", "--json", "--evidence", str(main_spec))
            self.assertEqual(plain_json.returncode, 0, plain_json.stderr)
            plain_doc = json.loads(plain_json.stdout)
            self.assertEqual(plain_doc["schema"], "xiryu-check/v1")
            self.assertNotIn("proof_bundle", plain_doc["results"][0])
            self.assertEqual(plain_doc["results"][0]["evidence"]["surface"], "core_xry")

            # Export proof bundle with human stdout + --json-out + --evidence.
            bundle_dir = t / "bundle_out"
            export_json_path = t / "export_report.json"
            exp = run_xiryu(
                "check",
                "--json-out",
                str(export_json_path),
                "--evidence",
                "--proof-bundle",
                str(bundle_dir),
                str(main_spec),
            )
            self.assertEqual(exp.returncode, 0, exp.stderr)
            self.assertIn("[xiryu] Result: VERIFIED\n", exp.stdout)
            self.assertIn("[xiryu] Proof bundle: ", exp.stdout)
            self._assert_human_scope_last(exp.stdout, "VERIFIED")

            exp_doc = json.loads(export_json_path.read_text(encoding="utf-8"))
            rec = exp_doc["results"][0]
            self.assertEqual(rec["status"], "VERIFIED")
            pb = rec["proof_bundle"]
            self.assertEqual(
                list(pb.keys()),
                [
                    "schema",
                    "action",
                    "bundle_dir",
                    "manifest_sha256",
                    "spec_sha256",
                    "dependency_count",
                    "obligation_count",
                    "steps",
                ],
            )
            self.assertEqual(pb["schema"], "xiryu-proof-bundle/v1")
            self.assertEqual(pb["action"], "export")
            self.assertEqual(pb["steps"], 2)
            self.assertEqual(pb["obligation_count"], 3)
            self.assertEqual(pb["dependency_count"], 1)
            manifest_sha = pb["manifest_sha256"]
            self.assertEqual(manifest_sha, sha256_file(bundle_dir / "manifest.json"))
            self.assertEqual(rec["evidence"]["proof_bundle"], pb)
            self.assertFalse((bundle_dir / "manifest.json.tmp").exists())

            manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema"], "xiryu-proof-bundle/v1")
            self.assertTrue(manifest["complete"])
            self.assertEqual(manifest["kernel_protocol"], "2")
            self.assertEqual([o["id"] for o in manifest["obligations"]], ["bmc@0", "bmc@1", "bmc@2"])
            self.assertEqual(
                (bundle_dir / manifest["inputs"]["root"]["bundle_path"]).read_bytes(),
                main_spec.read_bytes(),
            )
            self.assertEqual(
                (bundle_dir / manifest["inputs"]["dependencies"][0]["bundle_path"]).read_bytes(),
                (spec_dir / "sub" / "vars.xry").read_bytes(),
            )

            # Relocate bundle to another directory and run solver-free recheck (no PATH, bad XIRYU_CADICAL).
            reloc_root = t / "isolated"
            reloc_root.mkdir()
            reloc_bundle = reloc_root / "moved_bundle"
            shutil.copytree(bundle_dir, reloc_bundle)

            recheck_human = self._run_raw_xiryu(
                [
                    "check",
                    "--recheck-bundle",
                    "--manifest-sha256",
                    manifest_sha,
                    "--kernel",
                    str(KERNEL_BIN),
                    str(reloc_bundle),
                ],
                cwd=reloc_root,
                env=self._clean_recheck_env(None),
            )
            self.assertEqual(recheck_human.returncode, 0, recheck_human.stderr)
            self.assertIn("[xiryu] Result: VERIFIED\n", recheck_human.stdout)
            self.assertIn("[xiryu] Detail: RECHECK VERIFIED (3 saved BMC CNF/DRAT obligations", recheck_human.stdout)
            self._assert_human_scope_last(recheck_human.stdout, "VERIFIED")

            # Relocated JSON + --evidence check (using XIRYU_KERNEL env instead of --kernel).
            recheck_json = self._run_raw_xiryu(
                [
                    "check",
                    "--recheck-bundle",
                    "--manifest-sha256",
                    manifest_sha,
                    "--json",
                    "--evidence",
                    str(reloc_bundle),
                ],
                cwd=reloc_root,
                env=self._clean_recheck_env(KERNEL_BIN),
            )
            self.assertEqual(recheck_json.returncode, 0, recheck_json.stderr)
            rdoc = json.loads(recheck_json.stdout)
            self.assertEqual(rdoc["schema"], "xiryu-check/v1")
            self.assertEqual(rdoc["exit_code"], 0)
            rrec = rdoc["results"][0]
            self.assertEqual(rrec["status"], "VERIFIED")
            assert_scope_honest(self, "VERIFIED", "bmc", "", rrec["scope"], rrec["unmodeled"])
            self.assertIn("initial-state non-vacuity", rrec["unmodeled"])

            expected_recheck_keys = [
                "schema",
                "action",
                "bundle_dir",
                "manifest_sha256",
                "spec_sha256",
                "spec_matched_live_input",
                "obligation_count",
                "obligations_checked",
                "drat_checked_obligations",
                "rejected_obligations",
                "steps",
                "rechecked_by_kernel_only",
            ]
            self.assertEqual(list(rrec["proof_bundle"].keys()), expected_recheck_keys)
            self.assertEqual(rrec["proof_bundle"]["action"], "recheck")
            self.assertEqual(rrec["proof_bundle"]["obligation_count"], 3)
            self.assertEqual(rrec["proof_bundle"]["obligations_checked"], 3)
            self.assertEqual(rrec["proof_bundle"]["drat_checked_obligations"], 3)
            self.assertTrue(rrec["proof_bundle"]["rechecked_by_kernel_only"])
            self.assertIsNone(rrec["proof_bundle"]["spec_matched_live_input"])

            ev = rrec["evidence"]
            self.assertEqual(ev["schema"], "xiryu-evidence/v1")
            self.assertEqual(ev["surface"], "core_xry_proof_bundle")
            self.assertEqual(ev["stages"]["cnf_encoding"]["status"], "not_run")
            self.assertFalse(ev["stages"]["cnf_encoding"]["lean_model_reference"]["proves_rust_binary"])
            self.assertIs(ev["stages"]["solver"]["solver_trusted"], False)
            self.assertEqual(ev["stages"]["solver"]["evidence_kind"], "unsat_drat_kernel_rechecked")
            self.assertEqual(ev["stages"]["solver"]["drat_checked_obligations"], 3)
            self.assertIn("non_vacuity_not_rechecked", ev["stages"]["solver"]["assumptions"])
            self.assertIn("spec_to_cnf_translation_soundness", ev["proof_bundle"]["does_not_prove"])
            self.assertIn("initial_state_non_vacuity", ev["proof_bundle"]["does_not_prove"])
            self.assertIn("producer_authenticity", ev["proof_bundle"]["does_not_prove"])

            # Optional live [SPEC.xry] verification succeeds on matching spec and fails closed on drift or syntax error.
            live_ok = self._run_raw_xiryu(
                [
                    "check",
                    "--recheck-bundle",
                    "--manifest-sha256",
                    manifest_sha,
                    "--kernel",
                    str(KERNEL_BIN),
                    "--json",
                    "--evidence",
                    str(reloc_bundle),
                    str(main_spec),
                ],
                cwd=reloc_root,
                env=self._clean_recheck_env(None),
            )
            self.assertEqual(live_ok.returncode, 0, live_ok.stderr)
            live_doc = json.loads(live_ok.stdout)
            self.assertTrue(live_doc["results"][0]["proof_bundle"]["spec_matched_live_input"])
            self.assertEqual(live_doc["results"][0]["evidence"]["stages"]["parsing"]["status"], "executed")

            (spec_dir / "sub" / "vars.xry").write_text("int count 0..4\n", encoding="utf-8")
            live_drift = self._run_raw_xiryu(
                [
                    "check",
                    "--recheck-bundle",
                    "--manifest-sha256",
                    manifest_sha,
                    "--kernel",
                    str(KERNEL_BIN),
                    "--json",
                    "--evidence",
                    str(reloc_bundle),
                    str(main_spec),
                ],
                cwd=reloc_root,
                env=self._clean_recheck_env(None),
            )
            self.assertEqual(live_drift.returncode, 2)
            drift_rec = json.loads(live_drift.stdout)["results"][0]
            assert_scope_honest(self, "ERROR", "", "", drift_rec["scope"], drift_rec["unmodeled"])
            self.assertEqual(drift_rec["evidence"]["stages"]["solver"]["status"], "not_run")

            # Also test steps 0 (single bmc@0 obligation) roundtrip.
            s0 = t / "s0.xry"
            s0.write_text(STEPS_ZERO_XRY, encoding="utf-8")
            b0 = t / "bundle_0"
            r0 = run_xiryu("check", "--proof-bundle", str(b0), str(s0))
            self.assertEqual(r0.returncode, 0, r0.stderr)
            sha0 = sha256_file(b0 / "manifest.json")
            rc0 = self._run_raw_xiryu(
                ["check", "--recheck-bundle", "--manifest-sha256", sha0, "--kernel", str(KERNEL_BIN), str(b0)],
                cwd=reloc_root,
                env=self._clean_recheck_env(None),
            )
            self.assertEqual(rc0.returncode, 0, rc0.stderr)
            self._assert_human_scope_last(rc0.stdout, "VERIFIED")

    def test_non_verified_outcomes_write_no_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            viol = t / "viol.xry"
            viol.write_text(VIOLATION_BMC_XRY, encoding="utf-8")
            b_viol = t / "b_viol"
            r_viol = run_xiryu("check", "--proof-bundle", str(b_viol), str(viol))
            self.assertEqual(r_viol.returncode, 1)
            self.assertFalse((b_viol / "manifest.json").exists())

            vac = t / "vac.xry"
            vac.write_text(VACUOUS_BMC_XRY, encoding="utf-8")
            b_vac = t / "b_vac"
            r_vac = run_xiryu("check", "--proof-bundle", str(b_vac), str(vac))
            self.assertEqual(r_vac.returncode, 3)
            self.assertFalse((b_vac / "manifest.json").exists())

            # Portable Windows + POSIX fake kernel via make_python_exe
            fake_kernel = make_python_exe(
                t,
                "fake_kernel",
                "if len(sys.argv) > 1 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "print('REJECTED: injected refusal', file=sys.stderr)\n"
                "sys.exit(1)\n",
            )
            ok_spec = t / "ok.xry"
            ok_spec.write_text(
                "mode bmc\nsteps 1\nvar x\ninit x\naction keep: x => next.x\ninvariant x\n",
                encoding="utf-8",
            )
            b_rej = t / "b_rej"
            env_rej = dict(os.environ, XIRYU_KERNEL=str(fake_kernel))
            r_rej = self._run_raw_xiryu(
                ["check", "--proof-bundle", str(b_rej), str(ok_spec)],
                cwd=t,
                env=env_rej,
            )
            self.assertEqual(r_rej.returncode, 4, r_rej.stderr)
            self.assertFalse((b_rej / "manifest.json").exists())

            bad_syntax = t / "bad.xry"
            bad_syntax.write_text("not a valid spec\n", encoding="utf-8")
            b_bad = t / "b_bad"
            r_bad = run_xiryu("check", "--proof-bundle", str(b_bad), str(bad_syntax))
            self.assertEqual(r_bad.returncode, 2)
            self.assertFalse((b_bad / "manifest.json").exists())

    def test_tampering_inventory_duplicate_keys_and_kernel_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            spec = t / "spec.xry"
            spec.write_text(
                "mode bmc\nsteps 1\nvar x\ninit x\naction keep: x => next.x\ninvariant x\n",
                encoding="utf-8",
            )
            bundle = t / "bundle"
            r = run_xiryu("check", "--proof-bundle", str(bundle), str(spec))
            self.assertEqual(r.returncode, 0, r.stderr)
            good_sha = sha256_file(bundle / "manifest.json")

            def recheck(sha: str, extra: list[str] | None = None) -> subprocess.CompletedProcess[str]:
                args = [
                    "check",
                    "--recheck-bundle",
                    "--manifest-sha256",
                    sha,
                    "--kernel",
                    str(KERNEL_BIN),
                    *(extra or []),
                    str(bundle),
                ]
                return self._run_raw_xiryu(args, cwd=t, env=self._clean_recheck_env(None))

            # 1. Wrong manifest sha -> exit 2, solver stage is "not_run"
            res = recheck("f" * 64, ["--json", "--evidence"])
            self.assertEqual(res.returncode, 2)
            self.assertIn("manifest SHA-256 mismatch", res.stderr)
            err_doc = json.loads(res.stdout)
            self.assertEqual(err_doc["results"][0]["evidence"]["stages"]["solver"]["status"], "not_run")

            # 2. Non-executable --kernel -> exit 2, solver stage is "failed"
            bad_k = t / "not_exec_kernel"
            bad_k.write_text("x", encoding="utf-8")
            res_bk = self._run_raw_xiryu(
                [
                    "check",
                    "--recheck-bundle",
                    "--manifest-sha256",
                    good_sha,
                    "--kernel",
                    str(bad_k),
                    "--json",
                    "--evidence",
                    str(bundle),
                ],
                cwd=t,
                env=self._clean_recheck_env(None),
            )
            self.assertEqual(res_bk.returncode, 2)
            self.assertEqual(
                json.loads(res_bk.stdout)["results"][0]["evidence"]["stages"]["solver"]["status"],
                "failed",
            )

            # 3. Unreferenced extra file or rogue directory inside bundle -> exit 2
            extra_file = bundle / "inputs" / "backdoor.xry"
            extra_file.write_text("var z\n", encoding="utf-8")
            res = recheck(good_sha)
            self.assertEqual(res.returncode, 2)
            self.assertIn("unreferenced file", res.stderr)
            extra_file.unlink()

            rogue_dir = bundle / "extra_dir"
            rogue_dir.mkdir()
            res = recheck(good_sha)
            self.assertEqual(res.returncode, 2)
            self.assertIn("unexpected directory", res.stderr)
            rogue_dir.rmdir()

            # 4. Tamper saved CNF without updating manifest -> exit 2
            cnf0 = bundle / "obligations" / "bmc_0.cnf"
            orig_cnf0 = cnf0.read_bytes()
            cnf0.write_bytes(orig_cnf0 + b"c tamper\n")
            res = recheck(good_sha)
            self.assertEqual(res.returncode, 2)
            cnf0.write_bytes(orig_cnf0)

            # 5. Leftover .tmp file -> exit 2
            stale_tmp = bundle / "manifest.json.tmp"
            stale_tmp.write_text("{}", encoding="utf-8")
            res = recheck(good_sha)
            self.assertEqual(res.returncode, 2)
            self.assertIn("incomplete temporary file", res.stderr)
            stale_tmp.unlink()

            # 6. Duplicate JSON keys in manifest.json -> exit 2
            orig_manifest_raw = (bundle / "manifest.json").read_text(encoding="utf-8")
            dup_raw = orig_manifest_raw.rstrip().rstrip("}") + ',"steps":99}\n'
            (bundle / "manifest.json").write_text(dup_raw, encoding="utf-8")
            res = recheck(sha256_file(bundle / "manifest.json"))
            self.assertEqual(res.returncode, 2)
            self.assertIn("duplicate JSON key", res.stderr)
            (bundle / "manifest.json").write_text(orig_manifest_raw, encoding="utf-8")

            # 7. Re-hash with complete: false -> exit 2
            orig_manifest = json.loads(orig_manifest_raw)
            inc_manifest = dict(orig_manifest, complete=False)
            (bundle / "manifest.json").write_text(json.dumps(inc_manifest) + "\n", encoding="utf-8")
            res = recheck(sha256_file(bundle / "manifest.json"))
            self.assertEqual(res.returncode, 2)

            # 8. Re-hash with missing obligation bmc@1 -> exit 2
            miss_manifest = dict(orig_manifest, obligations=[orig_manifest["obligations"][0]])
            (bundle / "manifest.json").write_text(json.dumps(miss_manifest) + "\n", encoding="utf-8")
            res = recheck(sha256_file(bundle / "manifest.json"))
            self.assertEqual(res.returncode, 2)

            # 9. Swapped/invalid DRAT proof at bmc@0 -> kernel REJECTED (exit 4), obligations_checked == 1
            drat0 = bundle / "obligations" / "bmc_0.drat"
            bad_drat = b"d 1 0\n"
            drat0.write_bytes(bad_drat)
            bad_manifest = json.loads(json.dumps(orig_manifest))
            bad_manifest["obligations"][0]["drat_sha256"] = hashlib.sha256(bad_drat).hexdigest()
            bad_manifest["obligations"][0]["drat_bytes"] = len(bad_drat)
            (bundle / "manifest.json").write_text(json.dumps(bad_manifest) + "\n", encoding="utf-8")
            bad_sha = sha256_file(bundle / "manifest.json")

            res_rej_human = recheck(bad_sha)
            self.assertEqual(res_rej_human.returncode, 4, res_rej_human.stderr)
            self.assertIn("[xiryu] Result: REJECTED\n", res_rej_human.stdout)
            self._assert_human_scope_last(res_rej_human.stdout, "REJECTED")

            res_rej = recheck(bad_sha, ["--json", "--evidence"])
            self.assertEqual(res_rej.returncode, 4, res_rej.stderr)
            rej_doc = json.loads(res_rej.stdout)
            self.assertEqual(rej_doc["exit_code"], 4)
            rej_rec = rej_doc["results"][0]
            self.assertEqual(rej_rec["status"], "REJECTED")
            assert_scope_honest(self, "REJECTED", "bmc", "bmc@0", rej_rec["scope"], rej_rec["unmodeled"])
            self.assertEqual(rej_rec["proof_bundle"]["obligation_count"], 2)
            self.assertEqual(rej_rec["proof_bundle"]["obligations_checked"], 1)
            self.assertEqual(rej_rec["proof_bundle"]["drat_checked_obligations"], 0)
            self.assertEqual(rej_rec["proof_bundle"]["rejected_obligations"], 1)
            self.assertEqual(rej_rec["evidence"]["stages"]["solver"]["evidence_kind"], "kernel_rejected")

    def test_fail_closed_cli_validation_and_delegate_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            bmc = t / "bmc.xry"
            bmc.write_text("mode bmc\nsteps 1\nvar x\ninit x\naction keep: x => next.x\ninvariant x\n", encoding="utf-8")
            ind = t / "ind.xry"
            ind.write_text(INDUCTION_XRY, encoding="utf-8")

            non_empty = t / "non_empty"
            non_empty.mkdir()
            (non_empty / "existing.txt").write_text("keep", encoding="utf-8")
            reg_file = t / "existing_file"
            reg_file.write_text("x", encoding="utf-8")

            # Mutually exclusive / bad flag combos -> exit 2
            for bad_args in [
                ["check", "--proof-bundle", "", str(bmc)],
                ["check", "--proof-bundle", str(t / "b_ov"), "--json-out", str(t / "b_ov" / "manifest.json"), str(bmc)],
                ["check", "--proof-bundle", str(t / "b_ov2"), "--json-out", str(t / "b_ov2" / "sub" / "out.json"), str(bmc)],
                ["check", "--proof-bundle", str(t / "b_rev" / "sub"), "--json-out", str(t / "b_rev"), str(bmc)],
                ["check", "--recheck-bundle", "--manifest-sha256", "a" * 64, "--json-out", str(t / "b_rc" / "manifest.json"), str(t / "b_rc")],
                ["check", "--recheck-bundle", "--manifest-sha256", "a" * 64, "--json-out", str(t / "b_rc2"), str(t / "b_rc2" / "sub")],
                ["check", "--proof-bundle", str(t / "b1"), "--recheck-bundle", "--manifest-sha256", "a" * 64, str(bmc)],
                ["check", "--manifest-sha256", "a" * 64, str(bmc)],
                ["check", "--kernel", str(KERNEL_BIN), str(bmc)],
                ["check", "--recheck-bundle", str(t / "b1")],
                ["check", "--recheck-bundle", "--manifest-sha256", "nothex", str(t / "b1")],
                ["check", "--recheck-bundle", "--manifest-sha256", "a" * 64, str(t / "b1"), str(bmc), str(ind)],
                ["check", "--recheck-bundle", "--manifest-sha256", "a" * 64, "-v", str(t / "b1")],
                ["check", "--recheck-bundle", "--manifest-sha256", "a" * 64, "--no-cache", str(t / "b1")],
                ["check", "--recheck-bundle", "--manifest-sha256", "a" * 64, "--require-reference", str(t / "b1")],
                ["check", "--recheck-bundle", "--manifest-sha256", "a" * 64, "--reference-timeout", "5", str(t / "b1")],
                ["check", "--recheck-bundle", "--manifest-sha256", "a" * 64, "--reference-memory", "64", str(t / "b1")],
                ["check", "--recheck-bundle", "--manifest-sha256", "a" * 64, "--full-trace", str(t / "b1")],
                ["check", "--proof-bundle", str(t / "b1"), "--domain", "approval_flow", str(bmc)],
                ["check", "--proof-bundle", str(t / "b1"), "--auto-steps", "4", str(ind)],
                ["check", "--proof-bundle", str(t / "b1"), str(bmc), str(ind)],
                ["check", "--proof-bundle", str(t / "b_ind"), str(ind)],
                ["check", "--proof-bundle", str(non_empty), str(bmc)],
                ["check", "--proof-bundle", str(reg_file), str(bmc)],
            ]:
                r = run_xiryu(*bad_args, cwd=t)
                self.assertEqual(
                    r.returncode,
                    2,
                    f"expected exit 2 for {bad_args}, got {r.returncode}: {r.stdout} {r.stderr}",
                )
            self.assertFalse((t / "manifest.json").exists())

            # --json --proof-bundle on non-empty dir emits consistent xiryu-check/v1 ERROR document
            r_ne_json = run_xiryu("check", "--json", "--evidence", "--proof-bundle", str(non_empty), str(bmc))
            self.assertEqual(r_ne_json.returncode, 2)
            ne_doc = json.loads(r_ne_json.stdout)
            self.assertEqual(ne_doc["results"][0]["status"], "ERROR")
            self.assertEqual(ne_doc["results"][0]["evidence"]["stages"]["solver"]["status"], "not_run")

            # Stale xiryu-check/v1 --json-out file is deleted when --recheck-bundle is refused for missing positional
            stale_json = t / "stale_check.json"
            stale_json.write_text('{"schema":"xiryu-check/v1","exit_code":0,"results":[]}\n', encoding="utf-8")
            r_refused = run_xiryu("check", "--recheck-bundle", "--json-out", str(stale_json))
            self.assertEqual(r_refused.returncode, 2)
            self.assertFalse(stale_json.exists())

            # External ../ include escape refused at PreSolver even on a VIOLATION spec
            ext = t / "ext.xry"
            ext.write_text("var x\n", encoding="utf-8")
            sub = t / "sub"
            sub.mkdir()
            esc = sub / "esc.xry"
            esc.write_text("mode bmc\nsteps 1\ninclude ../ext.xry\ninit x\ninvariant x\n", encoding="utf-8")
            r_esc = run_xiryu("check", "--json", "--evidence", "--proof-bundle", str(t / "b_esc"), str(esc))
            self.assertEqual(r_esc.returncode, 2)
            self.assertFalse((t / "b_esc" / "manifest.json").exists())
            self.assertEqual(json.loads(r_esc.stdout)["results"][0]["evidence"]["stages"]["solver"]["status"], "not_run")

            # Intra-directory symlinked include refused on POSIX
            if os.name != "nt":
                real_inc_dir = sub / "real_inc"
                real_inc_dir.mkdir()
                (real_inc_dir / "v.xry").write_text("var y\n", encoding="utf-8")
                (sub / "sym_inc").symlink_to(real_inc_dir)
                sym_spec = sub / "sym_spec.xry"
                sym_spec.write_text(
                    "mode bmc\nsteps 1\ninclude sym_inc/v.xry\ninit y\naction s: y => next.y\ninvariant y\n",
                    encoding="utf-8",
                )
                r_sym = run_xiryu("check", "--proof-bundle", str(t / "b_sym"), str(sym_spec))
                self.assertEqual(r_sym.returncode, 2)
                self.assertFalse((t / "b_sym" / "manifest.json").exists())

                # Symlinked ancestor --json-out overlap rejected before running solver/writing bundle
                real_parent = t / "real_parent"
                real_parent.mkdir()
                link_parent = t / "link_parent"
                link_parent.symlink_to(real_parent)
                r_anc = run_xiryu(
                    "check",
                    "--proof-bundle",
                    str(real_parent / "b_new"),
                    "--json-out",
                    str(link_parent / "b_new" / "manifest.json"),
                    str(bmc),
                )
                self.assertEqual(r_anc.returncode, 2)
                self.assertEqual(r_anc.stdout, "")
                self.assertFalse((real_parent / "b_new" / "manifest.json").exists())

                # Trailing `/.` symlinked bundle dir rejected on --proof-bundle
                empty_target = t / "empty_target"
                empty_target.mkdir()
                sym_dir = t / "sym_dir"
                sym_dir.symlink_to(empty_target)
                r_sym_dot = run_xiryu("check", "--proof-bundle", f"{sym_dir}/.", str(bmc))
                self.assertEqual(r_sym_dot.returncode, 2)
                self.assertFalse((empty_target / "manifest.json").exists())

            # Python delegate.py refuses bundle flags with exit 2
            r_py = run_cli("check", "--proof-bundle", str(t / "b_py"), str(bmc))
            self.assertEqual(r_py.returncode, 2)
            r_py2 = run_cli("check", "--recheck-bundle", "--manifest-sha256", "a" * 64, str(t / "b_py"))
            self.assertEqual(r_py2.returncode, 2)


if __name__ == "__main__":
    unittest.main()
