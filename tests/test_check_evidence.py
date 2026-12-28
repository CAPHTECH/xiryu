"""Issue #196: opt-in per-stage trust assumptions and evidence (`check --json --evidence`).

Verifies:
* Without `--evidence`, `check --json` / `check --domain --json`, verdicts, and exit codes are unchanged.
* `--evidence` requires `--json` or `--json-out` and refuses Python DSFLs / `delegate.py` (exit 2).
* Distinguishes UNSAT DRAT kernel checks vs SAT witness checks across core `.xry` and declarative DSFLs.
* Keeps unexecuted (`not_run`), `not_applicable`, `truncated`, and `failed` stages strictly separate from
  `checked` / `executed` across `SPEC ERROR`, kernel `REJECTED`, and explicit-search timeout cutoffs.
* Shows `shared_frontend` (`xiryu-decl-ir`, `checked_by_tv: false`) explicitly for declarative DSFLs.
* Records `XiryuDeclSoundness.lean` Bool 1-step safety scope cleanly (`proves_rust_binary: false`,
  `cnf_encoding.status == "executed"`, plus out-of-fragment negative examples).
* Demonstrates a 2-case CI explicit-search gating check where verdict & exit code match (`VERIFIED` / 0)
  while `evidence.stages.explicit_search` differentiates complete vs truncated runs.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
import sys

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import KERNEL_BIN, REPO, requires_cadical, requires_kernel, run_cli, run_xiryu


MINIMAL_BOOL_1STEP_XRY = """mode bmc
steps 1
var a
var b
init not a and not b
action allow_a: not a and not b => next.a
forbid a and b
"""

MINIMAL_BOOL_1STEP_DSL = """mode bmc
steps 1
flags a, b
action allow_a: not a and not b => next.a
forbid a and b
"""

OUT_OF_FRAGMENT_XRY = """mode bmc
steps 2
enum st = idle | done
int n 0..2
init st == idle and n == 0
action step: st == idle => next.st == done and next.n == 1
forbid st == done and n == 2
"""

INDUCTION_VERIFY_XRY = """mode induction
steps 0
var ok
init ok
action keep: ok => next.ok
forbid not ok
"""

INDUCTION_CTI_XRY = """mode induction
steps 0
var a
var b
init not a and not b
action step: not a => next.a
forbid a and b
"""

VACUOUS_XRY = """mode bmc
steps 1
var a
init a
rule not a
action step: true => true
forbid a
"""

VIOLATION_XRY = """mode bmc
steps 1
var a
init not a
action step: not a => next.a
forbid a
"""

ORDER_FLOW_TOML = REPO / "examples" / "declarative" / "order_flow.toml"
ORDER_SAFE_DSL = REPO / "examples" / "declarative" / "order_safe.dsl"
ORDER_UNSAFE_DSL = REPO / "examples" / "declarative" / "order_unsafe.dsl"
APPROVAL_VIOL_AFLOW = REPO / "examples" / "approval_flow" / "unsafe.aflow"


def _write(tmp: str, name: str, text: str) -> str:
    p = Path(tmp) / name
    p.write_text(text, encoding="utf-8", newline="\n")
    return str(p)


def _make_fake_kernel(tmp: str, pass_first: int = 0, name: str = "fake_kernel") -> tuple[str, Path]:
    """Portable fake kernel wrapper: answers `--protocol`, delegates the first `pass_first`
    verify invocations atomically to the real `xiryu-kernel`, then rejects proofs."""
    py_script = Path(tmp) / f"{name}.py"
    calls_dir = Path(tmp) / f"{name}_calls"
    calls_dir.mkdir(parents=True, exist_ok=True)
    py_script.write_text(
        f"""#!{sys.executable}
import os, subprocess, sys
from pathlib import Path

if sys.argv[1:] == ["--protocol"]:
    print("xiryu-kernel protocol 2")
    raise SystemExit(0)

calls_dir = Path({str(calls_dir)!r})
idx = 0
while True:
    ticket = calls_dir / f"call_{{idx}}"
    try:
        fd = os.open(ticket, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        count = idx + 1
        break
    except FileExistsError:
        idx += 1

if count <= {pass_first}:
    data = sys.stdin.buffer.read()
    proc = subprocess.run([{str(KERNEL_BIN)!r}, *sys.argv[1:]], input=data, capture_output=True)
    sys.stdout.buffer.write(proc.stdout)
    sys.stderr.buffer.write(proc.stderr)
    raise SystemExit(proc.returncode)

print("REJECTED: stub rejected DRAT proof", file=sys.stderr)
raise SystemExit(1)
""",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        wrapper = Path(tmp) / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return str(wrapper), calls_dir
    py_script.chmod(py_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(py_script), calls_dir


@requires_cadical
@requires_kernel
class CheckEvidenceContractTest(unittest.TestCase):
    def test_default_json_and_verdicts_unchanged_and_json_out_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            v_path = _write(tmp, "v.xry", VIOLATION_XRY)
            plain_xry = run_xiryu("check", "--json", v_path)
            ev_xry = run_xiryu("check", "--json", "--evidence", v_path)
            self.assertEqual(plain_xry.returncode, 1, plain_xry.stderr)
            self.assertEqual(ev_xry.returncode, 1, ev_xry.stderr)

            d_plain = json.loads(plain_xry.stdout)
            d_ev = json.loads(ev_xry.stdout)
            self.assertEqual(list(d_plain), ["schema", "exit_code", "results"])
            self.assertEqual(list(d_ev), ["schema", "exit_code", "results"])
            r_plain = d_plain["results"][0]
            r_ev = d_ev["results"][0]
            self.assertNotIn("evidence", r_plain)
            self.assertIn("evidence", r_ev)
            self.assertEqual(
                {k: v for k, v in r_ev.items() if k != "evidence"},
                r_plain,
            )

            out_path = Path(tmp) / "out.json"
            plain_dom = run_xiryu(
                "check", "--json", "--domain", str(ORDER_FLOW_TOML), str(ORDER_UNSAFE_DSL)
            )
            ev_dom = run_xiryu(
                "check",
                "--json-out",
                str(out_path),
                "--evidence",
                "--domain",
                str(ORDER_FLOW_TOML),
                str(ORDER_UNSAFE_DSL),
            )
            self.assertEqual(plain_dom.returncode, ev_dom.returncode)
            r_dom_plain = json.loads(plain_dom.stdout)["results"][0]
            r_dom_ev = json.loads(out_path.read_text(encoding="utf-8"))["results"][0]
            self.assertNotIn("evidence", r_dom_plain)
            self.assertIn("evidence", r_dom_ev)
            # Compare every non-evidence field (normalizing the timing string in detail).
            for k in r_dom_plain:
                if k == "detail":
                    self.assertIn("1-step TV passed", r_dom_ev[k])
                else:
                    self.assertEqual(r_dom_ev[k], r_dom_plain[k], k)

    def test_evidence_flag_validation_and_python_dsfl_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xry = _write(tmp, "m.xry", MINIMAL_BOOL_1STEP_XRY)

            no_json = run_xiryu("check", "--evidence", xry)
            self.assertEqual(no_json.returncode, 2)
            self.assertIn("--evidence requires --json or --json-out", no_json.stderr)

            bad_inline = run_xiryu("check", "--json", "--evidence=1", xry)
            self.assertEqual(bad_inline.returncode, 2)
            self.assertIn("ignored explicit argument", bad_inline.stderr)

            py_dsfl = run_xiryu(
                "check", "--json", "--evidence", "--domain", "approval_flow", str(APPROVAL_VIOL_AFLOW)
            )
            self.assertEqual(py_dsfl.returncode, 2)
            self.assertIn("--evidence is only supported by native `xiryu check`", py_dsfl.stderr)

            direct_py = run_cli("check", "--json", "--evidence", xry)
            self.assertEqual(direct_py.returncode, 2)
            self.assertIn("--evidence is only supported by native `xiryu check`", direct_py.stderr)

    def test_unsat_drat_vs_sat_witness_across_core_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            safe = _write(tmp, "ind_ok.xry", INDUCTION_VERIFY_XRY)
            viol = _write(tmp, "viol.xry", VIOLATION_XRY)
            vac = _write(tmp, "vac.xry", VACUOUS_XRY)
            cti = _write(tmp, "cti.xry", INDUCTION_CTI_XRY)

            proc = run_xiryu("check", "--json", "--evidence", safe, viol, vac, cti)
            self.assertEqual(proc.returncode, 3, proc.stderr)
            results = json.loads(proc.stdout)["results"]
            self.assertEqual([r["status"] for r in results], ["VERIFIED", "VIOLATION", "VACUOUS", "INCONCLUSIVE"])

            ev_safe, ev_viol, ev_vac, ev_cti = [r["evidence"] for r in results]
            for ev in (ev_safe, ev_viol, ev_vac, ev_cti):
                self.assertEqual(ev["schema"], "xiryu-evidence/v1")
                self.assertEqual(ev["surface"], "core_xry")
                self.assertFalse(ev["shared_frontend"]["present"])
                self.assertEqual(ev["stages"]["dsfl_translation"]["status"], "not_applicable")
                self.assertEqual(ev["stages"]["explicit_search"]["status"], "not_applicable")
                self.assertFalse(ev["stages"]["solver"]["solver_trusted"])

            s_safe = ev_safe["stages"]["solver"]
            self.assertEqual(s_safe["status"], "checked")
            self.assertEqual(s_safe["evidence_kind"], "unsat_drat_kernel_checked")
            self.assertGreaterEqual(s_safe["drat_checked_obligations"], 2)
            self.assertIn("xiryu_kernel_tcb", s_safe["assumptions"])
            self.assertIn("rules_and_assumes_assumed", s_safe["assumptions"])

            s_viol = ev_viol["stages"]["solver"]
            self.assertEqual(s_viol["status"], "checked")
            self.assertEqual(s_viol["evidence_kind"], "sat_witness_cnf_checked")
            self.assertFalse(s_viol["semantics_replayed"])
            self.assertIn("not_kernel_checked", s_viol["assumptions"])
            self.assertIn("implementation_replay_unchecked", s_viol["assumptions"])

            s_vac = ev_vac["stages"]["solver"]
            self.assertEqual(s_vac["status"], "checked")
            self.assertEqual(s_vac["evidence_kind"], "unsat_drat_kernel_checked")
            self.assertEqual(s_vac["drat_checked_obligations"], 1)
            self.assertIn("vacuous_property_unchecked", s_vac["assumptions"])

            s_cti = ev_cti["stages"]["solver"]
            self.assertEqual(s_cti["status"], "checked")
            self.assertEqual(s_cti["evidence_kind"], "sat_witness_cnf_checked")
            self.assertIn("cti_start_may_be_unreachable", s_cti["assumptions"])

    def test_declarative_evidence_shared_frontend_and_replay_vs_drat(self) -> None:
        proc = run_xiryu(
            "check",
            "--json",
            "--evidence",
            "--domain",
            str(ORDER_FLOW_TOML),
            str(ORDER_SAFE_DSL),
            str(ORDER_UNSAFE_DSL),
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        r_safe, r_viol = json.loads(proc.stdout)["results"]

        ev_safe = r_safe["evidence"]
        self.assertEqual(ev_safe["surface"], "declarative_dsfl")
        sf = ev_safe["shared_frontend"]
        self.assertTrue(sf["present"])
        self.assertEqual(sf["component"], "xiryu-decl-ir")
        self.assertEqual(sf["shared_by"], ["path_a_xry", "path_b_semantics"])
        self.assertFalse(sf["checked_by_tv"])
        self.assertEqual(sf["assumption"], "shared_declarative_frontend_unproved")
        self.assertIn("shared_declarative_frontend_unproved", ev_safe["assumptions"])

        st_safe = ev_safe["stages"]
        self.assertEqual(st_safe["parsing"]["status"], "executed")
        self.assertTrue(st_safe["parsing"]["shared_frontend"])
        self.assertEqual(st_safe["dsfl_translation"]["status"], "checked")
        self.assertEqual(st_safe["dsfl_translation"]["evidence_kind"], "drat_1step_tv")
        self.assertEqual(st_safe["dsfl_translation"]["tv_status"], "PASS")
        self.assertGreaterEqual(st_safe["dsfl_translation"]["obligations_checked"], 1)
        self.assertEqual(st_safe["solver"]["evidence_kind"], "unsat_drat_kernel_checked")
        self.assertEqual(st_safe["explicit_search"]["status"], "checked")
        self.assertTrue(st_safe["explicit_search"]["completed"])
        self.assertGreaterEqual(st_safe["explicit_search"]["explored_states"], 1)

        s_viol = r_viol["evidence"]["stages"]["solver"]
        self.assertEqual(s_viol["status"], "checked")
        self.assertEqual(s_viol["evidence_kind"], "sat_witness_cnf_and_semantics_replayed")
        self.assertTrue(s_viol["semantics_replayed"])
        self.assertEqual(r_viol["evidence"]["stages"]["explicit_search"]["explicit_verdict"], "VIOLATION")

    def test_failures_and_rejections_never_report_unexecuted_as_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_xry = _write(tmp, "bad.xry", "mode bogus\n")
            p_err = run_xiryu("check", "--json", "--evidence", bad_xry)
            self.assertEqual(p_err.returncode, 2)
            r_err = json.loads(p_err.stdout)["results"][0]
            self.assertEqual(r_err["status"], "SPEC ERROR")
            st = r_err["evidence"]["stages"]
            self.assertEqual(st["parsing"]["status"], "failed")
            self.assertEqual(st["cnf_encoding"]["status"], "not_run")
            self.assertEqual(st["solver"]["status"], "not_run")
            self.assertEqual(st["dsfl_translation"]["status"], "not_applicable")
            self.assertEqual(st["explicit_search"]["status"], "not_applicable")

            bad_dsl = _write(tmp, "bad.dsl", "mode bmc\nhorizon 1\nunknown_directive foo\n")
            p_decl_err = run_xiryu(
                "check", "--json", "--evidence", "--domain", str(ORDER_FLOW_TOML), bad_dsl
            )
            self.assertEqual(p_decl_err.returncode, 2)
            st_d = json.loads(p_decl_err.stdout)["results"][0]["evidence"]["stages"]
            self.assertEqual(st_d["parsing"]["status"], "failed")
            self.assertEqual(st_d["dsfl_translation"]["status"], "not_run")
            self.assertEqual(st_d["cnf_encoding"]["status"], "not_run")
            self.assertEqual(st_d["solver"]["status"], "not_run")
            self.assertEqual(st_d["explicit_search"]["status"], "not_run")

            # Fake kernel rejecting every DRAT obligation:
            fake_kernel, _ = _make_fake_kernel(tmp, pass_first=0, name="reject_all")
            env = {**os.environ, "XIRYU_KERNEL": fake_kernel}
            safe_xry = _write(tmp, "safe.xry", VACUOUS_XRY)
            p_rej = run_xiryu("check", "--json", "--evidence", safe_xry, env=env)
            self.assertEqual(p_rej.returncode, 4, p_rej.stderr)
            r_rej = json.loads(p_rej.stdout)["results"][0]
            self.assertEqual(r_rej["status"], "REJECTED")
            self.assertIs(r_rej["evidence"]["kernel_certified"], False)
            self.assertEqual(r_rej["evidence"]["scope_kind"], "no_verdict")
            st_rej = r_rej["evidence"]["stages"]
            self.assertEqual(st_rej["cnf_encoding"]["status"], "executed")
            self.assertEqual(st_rej["solver"]["status"], "failed")
            self.assertEqual(st_rej["solver"]["evidence_kind"], "kernel_rejected")
            self.assertEqual(st_rej["solver"]["rejected_obligations"], 1)

            # On declarative DSFL, an immediate kernel rejection stops 1-step TV before solver/explicit:
            p_decl_rej = run_xiryu(
                "check", "--json", "--evidence", "--domain", str(ORDER_FLOW_TOML), str(ORDER_SAFE_DSL), env=env
            )
            self.assertEqual(p_decl_rej.returncode, 2, p_decl_rej.stderr)
            st_dr = json.loads(p_decl_rej.stdout)["results"][0]["evidence"]["stages"]
            self.assertEqual(st_dr["parsing"]["status"], "executed")
            self.assertEqual(st_dr["dsfl_translation"]["status"], "failed")
            self.assertEqual(st_dr["dsfl_translation"]["evidence_kind"], "kernel_rejected")
            self.assertEqual(st_dr["dsfl_translation"]["tv_status"], "ERROR")
            self.assertEqual(st_dr["cnf_encoding"]["status"], "not_run")
            self.assertEqual(st_dr["solver"]["status"], "not_run")
            self.assertEqual(st_dr["explicit_search"]["status"], "not_run")

            # On declarative DSFL when TV passes first and solver hits REJECTED:
            # Measure exact kernel calls during a steps=0 VERIFIED run (tv_calls + 1 solver UNSAT call).
            dsl_step0 = _write(
                tmp,
                "min_decl_0.dsl",
                "mode bmc\nsteps 0\nflags a\naction allow_a: not a => next.a\nforbid a\n",
            )
            cnt_kernel, calls_dir = _make_fake_kernel(tmp, pass_first=1000, name="count_tv")
            tv_pass = run_xiryu(
                "check",
                "--json",
                "--evidence",
                "--domain",
                "protocol",
                dsl_step0,
                env={**os.environ, "XIRYU_KERNEL": cnt_kernel},
            )
            self.assertEqual(tv_pass.returncode, 0, tv_pass.stderr)
            tv_calls = len(list(calls_dir.iterdir())) - 1
            self.assertGreaterEqual(tv_calls, 1)
            fake_after_tv, _ = _make_fake_kernel(tmp, pass_first=tv_calls, name="reject_solver")
            env_after_tv = {**os.environ, "XIRYU_KERNEL": fake_after_tv}
            p_decl_solver_rej = run_xiryu(
                "check", "--json", "--evidence", "--domain", "protocol", dsl_step0, env=env_after_tv
            )
            self.assertEqual(p_decl_solver_rej.returncode, 4, p_decl_solver_rej.stderr)
            r_dsr = json.loads(p_decl_solver_rej.stdout)["results"][0]
            self.assertEqual(r_dsr["status"], "REJECTED")
            self.assertIs(r_dsr["evidence"]["kernel_certified"], False)
            self.assertEqual(r_dsr["evidence"]["scope_kind"], "no_verdict")
            st_dsr = r_dsr["evidence"]["stages"]
            self.assertEqual(st_dsr["dsfl_translation"]["status"], "checked")
            self.assertEqual(st_dsr["cnf_encoding"]["status"], "executed")
            self.assertEqual(st_dsr["solver"]["status"], "failed")
            self.assertEqual(st_dsr["solver"]["evidence_kind"], "kernel_rejected")
            self.assertEqual(st_dsr["explicit_search"]["status"], "not_run")

            # Pre-solver and solver-setup failures keep CNF/explicit unexecuted:
            dsl_min = _write(tmp, "min_decl.dsl", MINIMAL_BOOL_1STEP_DSL)
            min_xry = _write(tmp, "min.xry", MINIMAL_BOOL_1STEP_XRY)
            p_auto = run_xiryu("check", "--json", "--evidence", "--auto-steps", "4", min_xry)
            self.assertEqual(p_auto.returncode, 2)
            st_auto = json.loads(p_auto.stdout)["results"][0]["evidence"]["stages"]
            self.assertEqual(st_auto["parsing"]["status"], "executed")
            self.assertEqual(st_auto["cnf_encoding"]["status"], "not_run")
            self.assertEqual(st_auto["solver"]["status"], "not_run")

            env_missing_kernel = {**os.environ, "XIRYU_KERNEL": str(Path(tmp) / "no_such_kernel")}
            p_setup_xry = run_xiryu("check", "--json", "--evidence", min_xry, env=env_missing_kernel)
            self.assertEqual(p_setup_xry.returncode, 2)
            st_sx = json.loads(p_setup_xry.stdout)["results"][0]["evidence"]["stages"]
            self.assertEqual(st_sx["parsing"]["status"], "executed")
            self.assertEqual(st_sx["cnf_encoding"]["status"], "not_run")
            self.assertEqual(st_sx["solver"]["status"], "failed")

            p_setup_decl = run_xiryu(
                "check", "--json", "--evidence", "--domain", "protocol", dsl_min, env=env_missing_kernel
            )
            self.assertEqual(p_setup_decl.returncode, 2)
            st_sd = json.loads(p_setup_decl.stdout)["results"][0]["evidence"]["stages"]
            self.assertEqual(st_sd["parsing"]["status"], "not_run")
            self.assertEqual(st_sd["solver"]["status"], "failed")

    def test_lean_model_reference_scope_and_negative_examples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            min_xry = _write(tmp, "min.xry", MINIMAL_BOOL_1STEP_XRY)
            out_of_frag = _write(tmp, "out.xry", OUT_OF_FRAGMENT_XRY)
            dsl_p = _write(tmp, "min_decl.dsl", MINIMAL_BOOL_1STEP_DSL)

            p_xry = run_xiryu("check", "--json", "--evidence", min_xry, out_of_frag)
            self.assertEqual(p_xry.returncode, 0, p_xry.stderr)
            r_in, r_out = json.loads(p_xry.stdout)["results"]

            c_in = r_in["evidence"]["stages"]["cnf_encoding"]
            self.assertEqual(c_in["status"], "executed")
            self.assertEqual(c_in["evidence_kind"], "unverified_rust_encoder")
            l_in = c_in["lean_model_reference"]
            self.assertEqual(l_in["theorem_scope"], "lean_model_bool_1step_safety_only")
            self.assertFalse(l_in["proves_rust_binary"])
            self.assertTrue(l_in["input_within_modeled_fragment"])
            self.assertEqual(l_in["out_of_fragment_reasons"], [])
            self.assertIn("rust_cnf_encoder_unproved", c_in["assumptions"])
            self.assertIn("lean_model_theorem_does_not_prove_rust_binary", c_in["assumptions"])

            c_out = r_out["evidence"]["stages"]["cnf_encoding"]
            self.assertEqual(c_out["status"], "executed")
            l_out = c_out["lean_model_reference"]
            self.assertFalse(l_out["proves_rust_binary"])
            self.assertFalse(l_out["input_within_modeled_fragment"])
            self.assertEqual(
                set(l_out["out_of_fragment_reasons"]),
                {"steps_gt_1", "non_bool_var_enum", "non_bool_var_int"},
            )
            self.assertIn("outside_lean_modeled_fragment", c_out["assumptions"])

            # Declarative Bool 1-step fragment (`protocol`) vs declarative workflow with states/roles/counter/horizon>1:
            p_decl_in = run_xiryu("check", "--json", "--evidence", "--domain", "protocol", dsl_p)
            self.assertEqual(p_decl_in.returncode, 0, p_decl_in.stderr)
            decl_in_cnf = json.loads(p_decl_in.stdout)["results"][0]["evidence"]["stages"]["cnf_encoding"]
            self.assertEqual(decl_in_cnf["status"], "executed")
            self.assertFalse(decl_in_cnf["lean_model_reference"]["proves_rust_binary"])
            self.assertTrue(decl_in_cnf["lean_model_reference"]["input_within_modeled_fragment"])

            p_decl_out = run_xiryu(
                "check", "--json", "--evidence", "--domain", str(ORDER_FLOW_TOML), str(ORDER_SAFE_DSL)
            )
            self.assertEqual(p_decl_out.returncode, 0, p_decl_out.stderr)
            decl_out_cnf = json.loads(p_decl_out.stdout)["results"][0]["evidence"]["stages"]["cnf_encoding"]
            self.assertFalse(decl_out_cnf["lean_model_reference"]["proves_rust_binary"])
            self.assertFalse(decl_out_cnf["lean_model_reference"]["input_within_modeled_fragment"])
            self.assertIn("non_bool_var_enum", decl_out_cnf["lean_model_reference"]["out_of_fragment_reasons"])

    def test_ci_explicit_search_gating_two_cases_same_verdict_different_evidence(self) -> None:
        complete = run_xiryu(
            "check", "--json", "--evidence", "--domain", str(ORDER_FLOW_TOML), str(ORDER_SAFE_DSL)
        )
        truncated = run_xiryu(
            "check",
            "--json",
            "--evidence",
            "--reference-timeout",
            "0",
            "--domain",
            str(ORDER_FLOW_TOML),
            str(ORDER_SAFE_DSL),
        )
        self.assertEqual(complete.returncode, 0, complete.stderr)
        self.assertEqual(truncated.returncode, 0, truncated.stderr)

        r_complete = json.loads(complete.stdout)["results"][0]
        r_trunc = json.loads(truncated.stdout)["results"][0]
        self.assertEqual(r_complete["status"], "VERIFIED")
        self.assertEqual(r_trunc["status"], "VERIFIED")
        self.assertEqual(r_complete["exit_code"], r_trunc["exit_code"])

        def ci_requires_complete_explicit(rec: dict) -> bool:
            exp = rec["evidence"]["stages"]["explicit_search"]
            return rec["status"] == "VERIFIED" and exp["status"] == "checked" and exp["completed"] is True

        self.assertTrue(ci_requires_complete_explicit(r_complete))
        self.assertFalse(ci_requires_complete_explicit(r_trunc))
        self.assertEqual(r_trunc["evidence"]["stages"]["explicit_search"]["status"], "truncated")
        self.assertEqual(r_trunc["evidence"]["stages"]["explicit_search"]["cutoff_reason"], "timeout")

        # With --require-reference, truncation becomes INCONCLUSIVE (exit 3) and marks forced_no_verdict ("no_verdict").
        req_ref = run_xiryu(
            "check",
            "--json",
            "--evidence",
            "--reference-timeout",
            "0",
            "--require-reference",
            "--domain",
            str(ORDER_FLOW_TOML),
            str(ORDER_SAFE_DSL),
        )
        self.assertEqual(req_ref.returncode, 3, req_ref.stderr)
        r_req = json.loads(req_ref.stdout)["results"][0]
        self.assertEqual(r_req["status"], "INCONCLUSIVE")
        exp_req = r_req["evidence"]["stages"]["explicit_search"]
        self.assertEqual(exp_req["status"], "truncated")
        self.assertEqual(exp_req["cutoff_reason"], "timeout")
        self.assertIn("no_verdict", exp_req["assumptions"])

    def test_ltl_beyond_bound_core_ltl_and_depth0_declarative_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Declarative bounded_ltl_beyond_bound (mode ltl horizon 2 VERIFIED, explicit VIOLATION at step 3)
            beyond_dsl = _write(
                tmp,
                "beyond.dsl",
                """mode ltl
horizon 2
states s0, s1, s2, bad
initial s0
roles u
transition ok1: s0 -> s1 by u
transition ok_loop: s1 -> s1 by u
transition go2: s0 -> s2 by u
transition go3: s2 -> bad by u
transition bad_loop: bad -> bad by u
must_settle s0 -> s1
""",
            )
            p_beyond = run_xiryu(
                "check", "--json", "--evidence", "--domain", str(ORDER_FLOW_TOML), beyond_dsl
            )
            self.assertEqual(p_beyond.returncode, 3, p_beyond.stderr)
            r_b = json.loads(p_beyond.stdout)["results"][0]
            self.assertEqual(r_b["status"], "INCONCLUSIVE")
            self.assertEqual(r_b["phase"], "bounded_ltl_beyond_bound")
            b_stages = r_b["evidence"]["stages"]
            self.assertEqual(b_stages["solver"]["evidence_kind"], "unsat_drat_kernel_checked")
            self.assertEqual(b_stages["explicit_search"]["status"], "checked")
            self.assertEqual(b_stages["explicit_search"]["explicit_verdict"], "VIOLATION")
            self.assertIn("bounded_ltl_counterexample_beyond_bound", r_b["evidence"]["assumptions"])
            self.assertIn("no_verdict", r_b["evidence"]["assumptions"])

            # 2. Core LTL bounded VERIFIED, ltl_complete VERIFIED, and ltl_completeness INCONCLUSIVE:
            ltl_ok = _write(
                tmp,
                "ltl_ok.xry",
                "mode ltl\nsteps 2\nvar a\ninit not a\naction go: true => next.a\neventually a\n",
            )
            ltlc_ok = _write(
                tmp,
                "ltlc_ok.xry",
                "mode ltl_complete\nsteps 2\nvar a\ninit not a\naction go: true => next.a\neventually a\n",
            )
            ltlc_inc = _write(
                tmp,
                "ltlc_inc.xry",
                "mode ltl_complete\nsteps 3\nvar r\nvar g\ninit not r and not g\n"
                "action req_on:  not r and not g => next.r\naction req_off: r and not g => not next.r\n"
                "action grant:   r and not g => next.g\naction done:    g => true\nstrong_fair grant\neventually g\n",
            )
            p_ltl = run_xiryu("check", "--json", "--evidence", ltl_ok, ltlc_ok, ltlc_inc)
            self.assertEqual(p_ltl.returncode, 3, p_ltl.stderr)
            res_ltl = json.loads(p_ltl.stdout)["results"]
            self.assertEqual([r["status"] for r in res_ltl], ["VERIFIED", "VERIFIED", "INCONCLUSIVE"])
            self.assertIn("bounded_lasso_length_only", res_ltl[0]["evidence"]["stages"]["solver"]["assumptions"])
            self.assertIn("deadlocking_runs_excluded", res_ltl[0]["evidence"]["stages"]["solver"]["assumptions"])
            self.assertIn("rules_assumes_and_fairness_assumed", res_ltl[1]["evidence"]["stages"]["solver"]["assumptions"])
            self.assertIn("completeness_bound_not_reached", res_ltl[2]["evidence"]["stages"]["solver"]["assumptions"])

            # 3. Depth-0 declarative VIOLATION: replayed against semantics without relying on cnf_reflects_spec:
            d0_dsl = _write(
                tmp,
                "d0_viol.dsl",
                "mode bmc\nsteps 0\nflags a\naction go: true => next.a\nforbid not a\n",
            )
            p_d0 = run_xiryu("check", "--json", "--evidence", "--domain", "protocol", d0_dsl)
            self.assertEqual(p_d0.returncode, 1, p_d0.stderr)
            r_d0 = json.loads(p_d0.stdout)["results"][0]
            s_d0 = r_d0["evidence"]["stages"]["solver"]
            self.assertEqual(s_d0["evidence_kind"], "sat_witness_cnf_and_semantics_replayed")
            self.assertEqual(s_d0["drat_checked_obligations"], 0)
            self.assertTrue(s_d0["semantics_replayed"])
            self.assertIn("shared_declarative_frontend_unproved", s_d0["assumptions"])
            self.assertNotIn("cnf_reflects_spec", s_d0["assumptions"])

    def test_bridge_metadata_across_core_statuses_and_code_refs(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            ind_ok_text = (
                "mode induction\nsteps 0\n"
                "#: src: src/escrow.rs:5#Escrow::ok\n"
                "var ok\n"
                "init ok\n"
                "#: src: src/escrow.rs:42#Escrow::keep, https://example.com/doc\n"
                "action keep: ok => next.ok\n"
                "#: id: prop_ok\n"
                "#: src: src/escrow.rs:10#Escrow::invariant\n"
                "forbid not ok\n"
            )
            ind_ok = _write(tmp, "ind_ok.xry", ind_ok_text)
            bmc_ok = _write(tmp, "bmc_ok.xry", MINIMAL_BOOL_1STEP_XRY)
            viol = _write(tmp, "viol.xry", VIOLATION_XRY)
            vac = _write(tmp, "vac.xry", VACUOUS_XRY)
            cti = _write(tmp, "cti.xry", INDUCTION_CTI_XRY)

            proc = run_xiryu("check", "--json", "--evidence", ind_ok, bmc_ok, viol, vac, cti)
            self.assertEqual(proc.returncode, 3, proc.stderr)
            results = json.loads(proc.stdout)["results"]
            self.assertEqual([r["status"] for r in results], ["VERIFIED", "VERIFIED", "VIOLATION", "VACUOUS", "INCONCLUSIVE"])

            ev_ind, ev_bmc, ev_viol, ev_vac, ev_cti = [r["evidence"] for r in results]
            self.assertEqual(ev_ind["spec_sha256"], hashlib.sha256(ind_ok_text.encode("utf-8")).hexdigest())
            self.assertEqual(ev_ind["scope_kind"], "unbounded_proof")
            self.assertEqual(ev_ind["bound_steps"], 0)
            self.assertIs(ev_ind["kernel_certified"], True)
            self.assertEqual(
                ev_ind["code_refs"],
                [
                    {"path": "src/escrow.rs", "symbol": "Escrow::ok", "line": 5, "role": "var", "decl": "ok", "id": None},
                    {"path": "src/escrow.rs", "symbol": "Escrow::invariant", "line": 10, "role": "invariant", "decl": None, "id": "prop_ok"},
                    {"path": "src/escrow.rs", "symbol": "Escrow::keep", "line": 42, "role": "action", "decl": "keep", "id": None},
                ],
            )

            self.assertEqual(ev_bmc["spec_sha256"], hashlib.sha256(MINIMAL_BOOL_1STEP_XRY.encode("utf-8")).hexdigest())
            self.assertEqual(ev_bmc["scope_kind"], "bounded_check")
            self.assertEqual(ev_bmc["bound_steps"], 1)
            self.assertIs(ev_bmc["kernel_certified"], True)
            self.assertEqual(ev_bmc["code_refs"], [])

            self.assertEqual(ev_viol["spec_sha256"], hashlib.sha256(VIOLATION_XRY.encode("utf-8")).hexdigest())
            self.assertEqual(ev_viol["scope_kind"], "single_trace")
            self.assertEqual(ev_viol["bound_steps"], 1)
            self.assertIs(ev_viol["kernel_certified"], False)
            self.assertEqual(ev_viol["code_refs"], [])
            self.assertEqual(ev_vac["spec_sha256"], hashlib.sha256(VACUOUS_XRY.encode("utf-8")).hexdigest())
            self.assertEqual(ev_vac["scope_kind"], "no_verdict")
            self.assertEqual(ev_vac["bound_steps"], 1)
            self.assertIs(ev_vac["kernel_certified"], False)
            self.assertEqual(ev_vac["code_refs"], [])
            self.assertEqual(ev_cti["spec_sha256"], hashlib.sha256(INDUCTION_CTI_XRY.encode("utf-8")).hexdigest())
            self.assertEqual(ev_cti["scope_kind"], "no_verdict")
            self.assertEqual(ev_cti["bound_steps"], 0)
            self.assertIs(ev_cti["kernel_certified"], False)
            self.assertEqual(ev_cti["code_refs"], [])

    def test_bridge_metadata_declarative_dsl_and_recheck_bundle(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            dsl_text = (
                "mode bmc\nhorizon 1\n"
                "states idle, done\n"
                "initial idle\n"
                "flags a, b\n"
                "#: src: src/flow.rs:12#Flow::guard\n"
                "assume not (a and b)\n"
                "#: src: src/flow.rs:30#Flow::allow\n"
                "transition allow_a: idle -> done when not a and not b set a\n"
                "#: id: inv_ab\n"
                "#: src: src/flow.rs:50#Flow::invariant\n"
                "forbid a and b\n"
            )
            dsl_path = _write(tmp, "flow.dsl", dsl_text)
            proc = run_xiryu("check", "--json", "--evidence", "--domain", "workflow", dsl_path)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ev = json.loads(proc.stdout)["results"][0]["evidence"]
            self.assertEqual(ev["spec_sha256"], hashlib.sha256(dsl_text.encode("utf-8")).hexdigest())
            self.assertEqual(ev["scope_kind"], "bounded_check")
            self.assertEqual(ev["bound_steps"], 1)
            self.assertIs(ev["kernel_certified"], True)
            self.assertEqual(
                ev["code_refs"],
                [
                    {"path": "src/flow.rs", "symbol": "Flow::guard", "line": 12, "role": "guard", "decl": None, "id": None},
                    {"path": "src/flow.rs", "symbol": "Flow::allow", "line": 30, "role": "action", "decl": "allow_a", "id": None},
                    {"path": "src/flow.rs", "symbol": "Flow::invariant", "line": 50, "role": "invariant", "decl": None, "id": "inv_ab"},
                ],
            )

            xry_path = _write(tmp, "b.xry", MINIMAL_BOOL_1STEP_XRY)
            bdir = Path(tmp) / "bundle"
            exp = run_xiryu("check", "--proof-bundle", str(bdir), xry_path)
            self.assertEqual(exp.returncode, 0, exp.stderr)
            manifest_sha = hashlib.sha256((bdir / "manifest.json").read_bytes()).hexdigest()
            rec = run_xiryu(
                "check",
                "--recheck-bundle",
                "--manifest-sha256",
                manifest_sha,
                "--kernel",
                str(KERNEL_BIN),
                "--json",
                "--evidence",
                str(bdir),
            )
            self.assertEqual(rec.returncode, 0, rec.stderr)
            rec_ev = json.loads(rec.stdout)["results"][0]["evidence"]
            self.assertEqual(rec_ev["spec_sha256"], hashlib.sha256(MINIMAL_BOOL_1STEP_XRY.encode("utf-8")).hexdigest())
            self.assertEqual(rec_ev["scope_kind"], "bounded_check")
            self.assertEqual(rec_ev["bound_steps"], 1)
            self.assertIs(rec_ev["kernel_certified"], True)
            self.assertEqual(rec_ev["code_refs"], [])


if __name__ == "__main__":
    unittest.main()
