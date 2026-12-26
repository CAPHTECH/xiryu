"""Regression checks for Issue #316 procedural concurrency DSFL PoC."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel

STUDY_DIR = REPO / "research" / "procedural-concurrency"
MODELS = STUDY_DIR / "models"
RESULTS = STUDY_DIR / "results.json"
_EXE = ".exe" if os.name == "nt" else ""
XIRYU = REPO / "xiryu-forge-rs" / "target" / "release" / f"xiryu{_EXE}"

sys.path.insert(0, str(STUDY_DIR))
import proc_dsfl  # noqa: E402


class ProceduralConcurrencyTest(unittest.TestCase):
    def test_recorded_artifacts_and_schema(self) -> None:
        for name in ("PROTOCOL.md", "README.md", "RESULTS.md", "results.json", "proc_dsfl.py", "run_study.py"):
            self.assertTrue((STUDY_DIR / name).is_file(), f"missing {name}")
        for mname in (
            "peterson_atomic.proc",
            "peterson_flag_then_turn.proc",
            "peterson_turn_then_flag.proc",
            "check_then_act_atomic.proc",
            "vacuous_assume.proc",
        ):
            self.assertTrue((MODELS / mname).is_file(), f"missing model {mname}")
        data = json.loads(RESULTS.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "xiryu-procedural-concurrency-eval/v1")
        self.assertEqual(data["issue"], 316)
        self.assertEqual(
            [v["reachable_states"] for v in data["peterson_variants"]],
            [10, 20, 32],
        )
        self.assertEqual(data["fault_injection"]["detected"], 3)
        self.assertEqual(data["fault_injection"]["total"], 3)
        self.assertEqual(data["liveness"]["peterson_flag_then_turn_fair"]["status"], "VERIFIED")
        self.assertEqual(data["liveness"]["peterson_flag_then_turn_fair"]["exit_code"], 0)

    def test_peterson_three_variants_correspondence_and_fault_injection(self) -> None:
        expected = [
            ("peterson_atomic.proc", 10, False),
            ("peterson_flag_then_turn.proc", 20, False),
            ("peterson_turn_then_flag.proc", 32, True),
        ]
        for fname, want_states, want_viol in expected:
            with self.subTest(model=fname):
                path = MODELS / fname
                prog = proc_dsfl.parse_proc(path.read_text(encoding="utf-8"), fname)
                ref = proc_dsfl.explore_ast_reference(prog)
                comp = proc_dsfl.compile_to_xry(prog, mode="bmc", steps=10)
                corr = proc_dsfl.verify_correspondence(prog, comp)
                self.assertEqual(corr["status"], "MATCH", corr["reason"])
                self.assertEqual(ref["reachable_states"], want_states)
                self.assertEqual(ref["violation"], want_viol)
                self.assertEqual(ref["deadlocks"], 0)

        p_ft = proc_dsfl.parse_proc((MODELS / "peterson_flag_then_turn.proc").read_text(encoding="utf-8"), "peterson_flag_then_turn.proc")
        fi = proc_dsfl.run_path_a_fault_injection(p_ft)
        self.assertEqual(fi["detected"], 3, fi)
        self.assertEqual(fi["total"], 3, fi)

    @requires_cadical
    @requires_kernel
    def test_native_xiryu_verdicts_reconstruction_deatomization_and_fairness(self) -> None:
        xiryu_bin = XIRYU

        # Reversed order: VIOLATION (exit 1) with source-level interleaving diagnosis
        p_rev = proc_dsfl.parse_proc((MODELS / "peterson_turn_then_flag.proc").read_text(encoding="utf-8"), "peterson_turn_then_flag.proc")
        comp_rev = proc_dsfl.compile_to_xry(p_rev, mode="bmc", steps=10)
        res_rev = proc_dsfl.run_xiryu_check(xiryu_bin, comp_rev.text)
        self.assertEqual(res_rev["status"], "VIOLATION")
        self.assertEqual(res_rev["exit_code"], 1)
        steps = proc_dsfl.reconstruct_trace(p_rev, comp_rev, res_rev)
        self.assertEqual(len(steps), 6)
        self.assertTrue(any(s.get("interleaving_note") for s in steps), steps)
        self.assertIn("turn = j", steps[1]["interleaving_note"] or "")
        self.assertIn("flag[i] = true", steps[1]["interleaving_note"] or "")

        # INCONCLUSIVE (exit 3) without helper invariants
        comp_ind = proc_dsfl.compile_to_xry(p_rev, mode="induction", steps=1)
        res_ind = proc_dsfl.run_xiryu_check(xiryu_bin, comp_ind.text)
        self.assertEqual(res_ind["status"], "INCONCLUSIVE")
        self.assertEqual(res_ind["exit_code"], 3)

        # VACUOUS (exit 3)
        p_vac = proc_dsfl.parse_proc((MODELS / "vacuous_assume.proc").read_text(encoding="utf-8"), "vacuous_assume.proc")
        comp_vac = proc_dsfl.compile_to_xry(p_vac, mode="bmc", steps=6)
        res_vac = proc_dsfl.run_xiryu_check(xiryu_bin, comp_vac.text)
        self.assertEqual(res_vac["status"], "VACUOUS")
        self.assertEqual(res_vac["exit_code"], 3)

        # De-atomization classification
        p_atom = proc_dsfl.parse_proc((MODELS / "peterson_atomic.proc").read_text(encoding="utf-8"), "peterson_atomic.proc")
        p_cta = proc_dsfl.parse_proc((MODELS / "check_then_act_atomic.proc").read_text(encoding="utf-8"), "check_then_act_atomic.proc")
        da_pet = proc_dsfl.analyze_atomicity(p_atom, xiryu_bin, bmc_steps=10)
        da_cta = proc_dsfl.analyze_atomicity(p_cta, xiryu_bin, bmc_steps=8)
        self.assertEqual(da_pet[0]["classification"], "SENSITIVE_TO_REORDERING")
        self.assertEqual(da_cta[0]["classification"], "REQUIRED_FOR_SEQUENTIAL_INTERLEAVING")

        # Fair vs unfair ltl_complete on peterson_atomic
        live_fair = proc_dsfl.compile_to_xry(p_atom, mode="ltl_complete", steps=1, liveness=True, fair_pids=(0, 1))
        res_fair = proc_dsfl.run_xiryu_check(xiryu_bin, live_fair.text, auto_steps=20)
        self.assertEqual(res_fair["status"], "VERIFIED")
        self.assertEqual(res_fair["exit_code"], 0)

        live_unfair = proc_dsfl.compile_to_xry(p_atom, mode="ltl_complete", steps=1, liveness=True, fair_pids=(1,))
        res_unfair = proc_dsfl.run_xiryu_check(xiryu_bin, live_unfair.text, auto_steps=12)
        self.assertEqual(res_unfair["status"], "VIOLATION")
        self.assertEqual(res_unfair["exit_code"], 1)


if __name__ == "__main__":
    unittest.main()
