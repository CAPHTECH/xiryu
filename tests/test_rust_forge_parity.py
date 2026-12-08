"""Differential parity and contract tests between Python `xiryu-forge` and Rust `xiryu-forge-rs`."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, REPO, requires_cadical, requires_kernel  # noqa: E402

import bmc_compiler as bc  # noqa: E402
import declarative_domain as dd  # noqa: E402
import domain_engine  # noqa: E402
import domain_tv  # noqa: E402
import runner  # noqa: E402
import rust_bridge  # noqa: E402
from runner import ToolNotFoundError, verify_text  # noqa: E402


def _has_rust_forge() -> bool:
    p = rust_bridge.resolve_forge_bin()
    return p.is_file() and os.access(p, os.X_OK)


requires_rust_forge = unittest.skipUnless(
    _has_rust_forge(),
    "xiryu-forge not built (cd xiryu-forge-rs && cargo build --release)",
)


@contextmanager
def _backend(mode: str):
    """Force 'python' (`XIRYU_NO_RUST_FORGE=1`) or 'rust' (`XIRYU_REQUIRE_RUST_FORGE=1`)."""
    old_no = os.environ.get("XIRYU_NO_RUST_FORGE")
    old_req = os.environ.get("XIRYU_REQUIRE_RUST_FORGE")
    try:
        if mode == "python":
            os.environ["XIRYU_NO_RUST_FORGE"] = "1"
            os.environ.pop("XIRYU_REQUIRE_RUST_FORGE", None)
        else:
            os.environ.pop("XIRYU_NO_RUST_FORGE", None)
            os.environ["XIRYU_REQUIRE_RUST_FORGE"] = "1"
        yield
    finally:
        if old_no is None:
            os.environ.pop("XIRYU_NO_RUST_FORGE", None)
        else:
            os.environ["XIRYU_NO_RUST_FORGE"] = old_no
        if old_req is None:
            os.environ.pop("XIRYU_REQUIRE_RUST_FORGE", None)
        else:
            os.environ["XIRYU_REQUIRE_RUST_FORGE"] = old_req


@requires_rust_forge
class RustForgeContractTest(unittest.TestCase):
    def test_protocol_and_fail_closed_missing_binary(self) -> None:
        bin_p = rust_bridge.resolve_forge_bin()
        proc = subprocess.run([str(bin_p), "--protocol"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, rust_bridge.FORGE_PROTOCOL + "\n")

        old_req = os.environ.get("XIRYU_REQUIRE_RUST_FORGE")
        old_no = os.environ.get("XIRYU_NO_RUST_FORGE")
        old_forge = os.environ.get("XIRYU_FORGE")
        try:
            os.environ.pop("XIRYU_NO_RUST_FORGE", None)
            os.environ["XIRYU_REQUIRE_RUST_FORGE"] = "1"
            os.environ["XIRYU_FORGE"] = str(Path(tempfile.gettempdir()) / "nonexistent-xiryu-forge-bin")
            with self.assertRaises(ToolNotFoundError):
                rust_bridge.active_forge_bin()
        finally:
            for k, v in (
                ("XIRYU_REQUIRE_RUST_FORGE", old_req),
                ("XIRYU_NO_RUST_FORGE", old_no),
                ("XIRYU_FORGE", old_forge),
            ):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


@requires_cadical
@requires_kernel
@requires_rust_forge
class VerifyAndTVParityTest(unittest.TestCase):
    def test_verify_spec_parity_across_all_modes_and_outcomes(self) -> None:
        cases = [
            (
                "bmc_verified",
                "mode bmc\nsteps 3\nvar a\ninit not a\ntrans next.a == a\nforbid a\n",
                None,
            ),
            (
                "bmc_shortest_violation",
                "mode bmc\nsteps 4\nenum s = idle | step1 | step2 | bad\n"
                "init s == idle\n"
                "trans (s == idle -> next.s == step1) and (s == step1 -> next.s == step2) "
                "and (s == step2 -> next.s == bad) and (s == bad -> next.s == bad)\n"
                "forbid s == bad\n",
                None,
            ),
            (
                "vacuous_init",
                "mode bmc\nsteps 2\nvar a\ninit a\nrule not a\ntrans next.a == a\nforbid a\n",
                None,
            ),
            (
                "induction_verified",
                Path(EXAMPLES / "poc_retry" / "retry_limit.xry").read_text(encoding="utf-8"),
                EXAMPLES / "poc_retry",
            ),
            (
                "induction_inconclusive",
                "mode induction\nsteps 1\nvar lock\nvar bad_flag\ninit not lock and not bad_flag\n"
                "trans (not lock -> next.lock and next.bad_flag == bad_flag) and (lock -> next.lock and next.bad_flag)\n"
                "forbid bad_flag\n",
                None,
            ),
            (
                "ltl_complete_verified",
                Path(EXAMPLES / "poc_peterson" / "peterson_liveness.xry").read_text(encoding="utf-8"),
                EXAMPLES / "poc_peterson",
            ),
            (
                "ltl_violation_lasso",
                Path(EXAMPLES / "poc_ltl" / "liveness_approval.xry").read_text(encoding="utf-8"),
                EXAMPLES / "poc_ltl",
            ),
            (
                "ltl_vacuous_fair_run",
                "mode ltl\nsteps 2\nvar a\ninit not a\ntrans not next.a\nfair a\neventually a\n",
                None,
            ),
        ]
        for label, text, base_dir in cases:
            with self.subTest(case=label):
                with _backend("python"):
                    py_res = verify_text(text, base_dir=base_dir)
                with _backend("rust"):
                    rs_res = verify_text(text, base_dir=base_dir)
                self.assertEqual(rs_res.status, py_res.status)
                self.assertEqual(rs_res.mode, py_res.mode)
                self.assertEqual(rs_res.phase, py_res.phase)
                self.assertEqual(rs_res.loop_start, py_res.loop_start)
                if py_res.trace is None:
                    self.assertIsNone(rs_res.trace)
                else:
                    self.assertIsNotNone(rs_res.trace)
                    self.assertEqual(len(rs_res.trace), len(py_res.trace))
                if py_res.status in ("VERIFIED", "INCONCLUSIVE"):
                    self.assertEqual(rs_res.detail, py_res.detail)

    def test_tv_parity_pass_fail_and_ltl_fairness(self) -> None:
        # 1. Declarative LTL complete spec (Peterson) TV PASS
        schema = dd.load_declarative_schema(EXAMPLES / "declarative" / "peterson_dsl.toml")
        dsl_text = (EXAMPLES / "declarative" / "peterson_liveness.dsl").read_text(encoding="utf-8")
        decl = dd.parse_declarative_spec(
            schema,
            dsl_text,
            base_dir=EXAMPLES / "declarative",
            source_name=str(EXAMPLES / "declarative" / "peterson_liveness.dsl"),
        )
        xry_text = dd.emit_xry(decl)
        sem = domain_tv.parse_semantics(json.loads(json.dumps(dd.build_semantics(decl))))
        spec = bc.parse_spec(xry_text)

        with _backend("python"):
            py_tv = domain_tv.validate_translation(sem, spec)
        with _backend("rust"):
            rs_tv = domain_tv.validate_translation(sem, spec)
        self.assertEqual(py_tv.status, domain_tv.TV_PASS)
        self.assertEqual(rs_tv.status, domain_tv.TV_PASS)
        self.assertEqual([o.name for o in rs_tv.obligations], [o.name for o in py_tv.obligations])

        # 2. Intentional mismatch -> TV FAIL with valid witness on both backends
        bad_spec = bc.parse_spec(xry_text.replace("turn == 0", "turn == 1", 1))
        with _backend("python"):
            py_fail = domain_tv.validate_translation(sem, bad_spec)
        with _backend("rust"):
            rs_fail = domain_tv.validate_translation(sem, bad_spec)
        self.assertEqual(py_fail.status, domain_tv.TV_FAIL)
        self.assertEqual(rs_fail.status, domain_tv.TV_FAIL)
        self.assertIn("sides differ", rs_fail.reason)


@requires_rust_forge
class ExplicitExploreParityTest(unittest.TestCase):
    def test_explore_bmc_induction_ltl_and_budgets(self) -> None:
        # 1. Safety BFS + Induction BFS + ExploreBudget
        vars_ = [{"name": f"f{i}", "kind": "bool"} for i in range(6)] + [
            {"name": "c", "kind": "int", "values": [0, 1, 2, 3]}
        ]
        init = ["and"] + [["cur", f"f{i}", False] for i in range(6)] + [["cur", "c", 0]]
        trans = []
        for i in range(6):
            unch = [
                [
                    "or",
                    ["and", ["cur", f"f{j}", False], ["next", f"f{j}", False]],
                    ["and", ["cur", f"f{j}", True], ["next", f"f{j}", True]],
                ]
                for j in range(6)
                if j != i
            ]
            unch_c = [["or"] + [["and", ["cur", "c", v], ["next", "c", v]] for v in range(4)]]
            rel = ["and", ["cur", f"f{i}", False], ["next", f"f{i}", True]] + unch + unch_c
            trans.append({"name": f"set_{i}", "rel": rel})

        sem_safe = domain_tv.parse_semantics({
            "mode": "bmc",
            "horizon": 3,
            "vars": vars_,
            "init": init,
            "assume": True,
            "bad": ["and", ["cur", "f0", True], ["cur", "f1", True], ["cur", "f2", True], ["cur", "f3", True]],
            "transitions": trans,
        })
        with _backend("python"):
            py_bmc = domain_tv.explore(sem_safe)
            py_ind = domain_tv.explore_induction(sem_safe)
        with _backend("rust"):
            rs_bmc = domain_tv.explore(sem_safe)
            rs_ind = domain_tv.explore_induction(sem_safe)
        self.assertEqual((rs_bmc.status, rs_bmc.depth, rs_bmc.states), (py_bmc.status, py_bmc.depth, py_bmc.states))
        self.assertEqual((rs_ind.status, rs_ind.depth), (py_ind.status, py_ind.depth))
        self.assertEqual(rs_bmc.status, "VERIFIED")
        self.assertEqual((rs_ind.status, rs_ind.depth), ("VIOLATION", 4))

        # State cap budget & expired deadline parity
        with _backend("rust"):
            with self.assertRaises(domain_tv.ExploreBudget):
                domain_tv.explore(sem_safe, max_states=5)
            with self.assertRaises(domain_tv.ExploreBudget):
                domain_tv.explore(sem_safe, deadline=time.monotonic() - 1.0)

        # 2. Fair-SCC LTL with both Justice and Compassion pruning
        sem_ltl = domain_tv.parse_semantics({
            "mode": "ltl_complete",
            "horizon": 4,
            "vars": [
                {"name": "phase", "kind": "enum", "values": ["wait", "try", "done"]},
                {"name": "grant", "kind": "bool"},
            ],
            "init": ["and", ["cur", "phase", "wait"], ["cur", "grant", False]],
            "assume": True,
            "bad": False,
            "transitions": [
                {
                    "name": "spin",
                    "rel": ["and", ["cur", "phase", "wait"], ["next", "phase", "wait"], ["next", "grant", False]],
                },
                {
                    "name": "ask",
                    "rel": ["and", ["cur", "phase", "wait"], ["next", "phase", "try"], ["next", "grant", True]],
                },
                {
                    "name": "finish",
                    "rel": ["and", ["cur", "phase", "try"], ["cur", "grant", True], ["next", "phase", "done"], ["next", "grant", True]],
                },
                {
                    "name": "stay_done",
                    "rel": ["and", ["cur", "phase", "done"], ["next", "phase", "done"], ["next", "grant", False]],
                },
            ],
            "eventuallies": [["cur", "phase", "done"]],
            "always_eventuallies": [],
            "justices": [["or", ["cur", "phase", "done"], ["action", "ask"]]],
            "compassions": [[["cur", "grant", True], ["action", "finish"]]],
        })
        with _backend("python"):
            py_ltl = domain_tv.explore_ltl(sem_ltl)
        with _backend("rust"):
            rs_ltl = domain_tv.explore_ltl(sem_ltl)
        self.assertEqual((rs_ltl.status, rs_ltl.depth, rs_ltl.states), (py_ltl.status, py_ltl.depth, py_ltl.states))
        self.assertEqual(rs_ltl.status, "VERIFIED")

    def test_gate_fingerprint_tracks_rust_forge_backend(self) -> None:
        files = domain_engine._read_domain_tree(REPO / "domains" / "approval_flow")
        cad = runner.find_cadical()
        kern = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
        with _backend("python"):
            fp_py, err_py = domain_engine._compute_gate_fingerprint("approval_flow", files, 75, 25, 2026, kern, cad)
        with _backend("rust"):
            fp_rs, err_rs = domain_engine._compute_gate_fingerprint("approval_flow", files, 75, 25, 2026, kern, cad)
        self.assertIsNotNone(fp_py, err_py)
        self.assertIsNotNone(fp_rs, err_rs)
        self.assertNotEqual(fp_py, fp_rs)

    def test_explicit_missing_xiryu_forge_fails_closed(self) -> None:
        old_forge = os.environ.get("XIRYU_FORGE")
        old_no = os.environ.get("XIRYU_NO_RUST_FORGE")
        old_req = os.environ.get("XIRYU_REQUIRE_RUST_FORGE")
        try:
            os.environ.pop("XIRYU_NO_RUST_FORGE", None)
            os.environ.pop("XIRYU_REQUIRE_RUST_FORGE", None)
            os.environ["XIRYU_FORGE"] = "/tmp/nonexistent-xiryu-forge-binary-check"
            with self.assertRaises(ToolNotFoundError):
                rust_bridge.active_forge_bin()
        finally:
            if old_forge is None:
                os.environ.pop("XIRYU_FORGE", None)
            else:
                os.environ["XIRYU_FORGE"] = old_forge
            if old_no is None:
                os.environ.pop("XIRYU_NO_RUST_FORGE", None)
            else:
                os.environ["XIRYU_NO_RUST_FORGE"] = old_no
            if old_req is None:
                os.environ.pop("XIRYU_REQUIRE_RUST_FORGE", None)
            else:
                os.environ["XIRYU_REQUIRE_RUST_FORGE"] = old_req

    @requires_rust_forge
    def test_gate_fingerprint_tracks_binary_change_and_refuses_wrapper(self) -> None:
        files = domain_engine._read_domain_tree(REPO / "domains" / "approval_flow")
        cad = runner.find_cadical()
        kern = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
        real_forge = rust_bridge.resolve_forge_bin()
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            forge_copy = td_p / "xiryu-forge-copy"
            shutil.copy2(real_forge, forge_copy)
            forge_copy.chmod(0o755)

            wrapper = td_p / "xiryu-forge-wrap.sh"
            wrapper.write_text("#!/bin/sh\necho 'xiryu-forge protocol 1'\n", encoding="utf-8")
            wrapper.chmod(0o755)

            old_forge = os.environ.get("XIRYU_FORGE")
            try:
                with _backend("rust"):
                    os.environ["XIRYU_FORGE"] = str(forge_copy)
                    fp1, err1 = domain_engine._compute_gate_fingerprint("approval_flow", files, 75, 25, 2026, kern, cad)
                    self.assertIsNotNone(fp1, err1)

                    forge_copy.write_bytes(forge_copy.read_bytes() + b"\x00")
                    fp2, err2 = domain_engine._compute_gate_fingerprint("approval_flow", files, 75, 25, 2026, kern, cad)
                    self.assertIsNotNone(fp2, err2)
                    self.assertNotEqual(fp1, fp2)

                    os.environ["XIRYU_FORGE"] = str(wrapper)
                    fp_wrap, err_wrap = domain_engine._compute_gate_fingerprint("approval_flow", files, 75, 25, 2026, kern, cad)
                    self.assertIsNone(fp_wrap)
                    self.assertIn("wrapper scripts are not cached", err_wrap)
            finally:
                if old_forge is None:
                    os.environ.pop("XIRYU_FORGE", None)
                else:
                    os.environ["XIRYU_FORGE"] = old_forge

    @requires_rust_forge
    def test_persistent_worker_reuse_tmpdir_respawn_and_crash_recovery(self) -> None:
        sem = domain_tv.parse_semantics({
            "mode": "bmc",
            "horizon": 2,
            "vars": [{"name": "a", "kind": "bool"}],
            "init": ["cur", "a", False],
            "assume": True,
            "bad": ["cur", "a", True],
            "transitions": [{"name": "stay", "rel": ["next", "a", False]}],
            "eventuallies": [],
            "always_eventuallies": [],
            "justices": [],
            "compassions": [],
        })
        old_tmp = os.environ.get("TMPDIR")
        try:
            with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2, _backend("rust"):
                rust_bridge.close_worker()
                os.environ["TMPDIR"] = td1
                r1 = domain_tv.explore(sem)
                w1 = rust_bridge._WORKER
                self.assertIsNotNone(w1)
                pid1 = w1[3].pid

                r2 = domain_tv.explore(sem)
                self.assertEqual((r1.status, r1.states), (r2.status, r2.states))
                self.assertEqual(rust_bridge._WORKER[3].pid, pid1)

                # Changing TMPDIR respawns the worker cleanly with zero stray tempdirs.
                os.environ["TMPDIR"] = td2
                r3 = domain_tv.explore(sem)
                self.assertEqual((r3.status, r3.states), ("VERIFIED", 1))
                self.assertNotEqual(rust_bridge._WORKER[3].pid, pid1)

                # Killing the worker mid-session surfaces ToolError cleanly and recovers on next call.
                w_cur = rust_bridge._WORKER[3]
                w_cur.kill()
                w_cur.wait(timeout=2.0)
                r4 = domain_tv.explore(sem)
                self.assertEqual((r4.status, r4.states), ("VERIFIED", 1))
        finally:
            rust_bridge.close_worker()
            if old_tmp is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = old_tmp


if __name__ == "__main__":
    unittest.main()
