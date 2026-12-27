"""The Rust declarative DSFL engine (Issue #137 Phase 1b, from test_rust_declarative_parity.py).

Until Phase 1b these tests compared the Rust engine with the pure-Python one. The native verdict of
every template `[[examples]]` entry is in the golden corpus `declarative`; what stays here pins the
compiler's outputs (Path A `.xry` and Path B semantics, by digest), the gate reports (of the native
`xiryu domain check`, read by `native_gate`; the gate is native only since Issue #137 P2b), the standalone
`xiryu-forge decl-gate` / `decl-check` commands and the review regressions, each with the value both
engines agreed on. A missing binary fails these tests; nothing skips.

To re-pin after a deliberate, reviewed change, print the new value from the failing assertion and
state the reason in the commit."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import REPO
from native_cli import forge_bin, run_exe, run_native

import bmc_compiler as bc
import declarative_domain as dd
import declarative_schema
import runner
import rust_bridge

ALL_SCHEMAS = [
    *[p for _, p in declarative_schema.list_declarative_templates()],
    REPO / "examples/declarative/order_flow.toml",
    REPO / "examples/declarative/peterson_dsl.toml",
    REPO / "examples/declarative/approval_declarative.toml",
]
STATE_MACHINE = declarative_schema.TEMPLATES_DIR / "state_machine.toml"


_GATE_PASSED = re.compile(r"\[domain\] Declarative gate PASSED: (.+) \((\d+)/(\d+) examples verified with 1-step DRAT TV\)$")
_GATE_FAILED = re.compile(r"\[domain\] Declarative gate FAILED: (.+) \((\d+) failure\(s\)\)$")


def native_gate(schema_path, *, cwd=REPO) -> dict:
    """The declarative acceptance gate as the native `xiryu domain check <schema>` reports it (Issue #137 P2b: the
    Python `declarative_gate.run_declarative_gate` is gone). Keys as its report had them: `passed`, `domain`,
    `examples_passed` (the `[domain]   example <name>: ok` lines), `examples_total` (printed only by a passing
    gate, `None` otherwise) and `failures` (the `[domain]   FAIL: <msg>` lines, in order); plus `returncode` /
    `stdout` / `stderr`. A run that ends in neither summary line (exit 2: invalid TOML, ...) fails the test."""
    p = run_native(["domain", "check", schema_path], cwd=cwd)
    lines = p.stdout.splitlines()
    last = lines[-1] if lines else ""
    rep = {"returncode": p.returncode, "stdout": p.stdout, "stderr": p.stderr,
           "examples_passed": sum(1 for ln in lines if re.match(r"\[domain\]   example .+: ok( |$)", ln)),
           "failures": [ln[len("[domain]   FAIL: "):] for ln in lines if ln.startswith("[domain]   FAIL: ")]}
    if (m := _GATE_PASSED.match(last)) is not None and p.returncode == 0:
        assert int(m.group(2)) == rep["examples_passed"], p.stdout
        return {**rep, "passed": True, "domain": m.group(1), "examples_total": int(m.group(3))}
    if (m := _GATE_FAILED.match(last)) is not None and p.returncode == 1:
        assert int(m.group(2)) == len(rep["failures"]), p.stdout
        return {**rep, "passed": False, "domain": m.group(1), "examples_total": None}
    raise AssertionError(f"`xiryu domain check {schema_path}` gave no gate verdict (exit {p.returncode}):\n"
                         f"{p.stdout}{p.stderr}")


def _tools() -> tuple[str, str]:
    return runner.find_cadical(), runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")


def _digest(res: dict) -> str:
    doc = {k: res[k] for k in ("xry", "semantics", "mode", "steps", "used_macros", "used_expr_macros",
                                "used_effect_macros")}
    return hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=True).encode()).hexdigest()[:16]


# Values recorded from the Rust engine; the compile digests were checked equal to the pure-Python engine's
# output for all 57 examples when they were recorded (Phase 1b).
EXPECTED_DECL_COMPILE = {'cluster.toml#example:cluster_quorum_rolling_verified': '194e481ba3b1225e',
 'cluster.toml#example:cluster_quorum_violation': '6675e9e643fb6d24',
 'cluster.toml#example:cluster_single_leader_violation': '78994d79b1a5b712',
 'cluster.toml#example:cluster_total_outage_violation': 'b270845bf4077fae',
 'cluster.toml#example:cluster_outbox_no_data_loss_verified': 'db461dfeec925aea',
 'cluster.toml#example:cluster_no_data_loss_violation': 'ebdf1d8795558fe6',
 'cluster.toml#example:cluster_always_recovers_verified': 'df233bde20ec55c6',
 'cluster.toml#example:cluster_always_recovers_violation': 'cbda1bf1307d56fb',
 'cluster.toml#example:cluster_queue_drains_verified': 'e812275091836e11',
 'cluster.toml#example:cluster_queue_drains_violation': '32f44e33f69936d8',
 'cluster.toml#example:drain_and_upgrade_verified': 'd0613a2f1cd93041',
 'cluster.toml#example:drain_and_upgrade_reaches_upgraded_violation': '3a552cfb7a7abbf6',
 'config_policy.toml#example:policy_static_all_verified': '54d2acfefd8f181b',
 'config_policy.toml#example:policy_dynamic_rollout_verified': '3142c49dc6944d4d',
 'config_policy.toml#example:policy_forbid_flag_violation': '473238abc499edf6',
 'config_policy.toml#example:policy_forbid_public_db_violation': '3bff3df54ffe00fb',
 'config_policy.toml#example:policy_forbid_broad_public_db_violation': '9a2404a048688991',
 'config_policy.toml#example:policy_forbid_external_db_violation': '7bc427cadb191089',
 'config_policy.toml#example:policy_require_auth_violation': 'f89f679c42d351d4',
 'config_policy.toml#example:policy_require_encryption_violation': '5eea030347897a21',
 'config_policy.toml#example:policy_require_healthy_violation': '34f42cc6ed028518',
 'config_policy.toml#example:policy_spof_violation': 'ce4de9024f9a6c1c',
 'db_migration.toml#example:expand_contract_safety_verified': 'e08777db6823d316',
 'db_migration.toml#example:expand_contract_completion_verified': 'ac0772bc4032bb68',
 'db_migration.toml#example:broken_client_io_violation': 'b19fea110405db5a',
 'db_migration.toml#example:unmigrated_cutover_violation': '7b0cee7f4a6d4452',
 'db_migration.toml#example:constraint_crash_violation': '8049c6bae6be1a4b',
 'db_migration.toml#example:migration_stalled_violation': '569e14d0192f0a25',
 'db_migration.toml#example:expand_and_switch_verified': 'a06c25bd48682901',
 'db_migration.toml#example:expand_and_switch_cutover_observed_violation': '01e341794b46d864',
 'protocol.toml#example:proto_induction_verified': 'ffb31c8e44937317',
 'protocol.toml#example:proto_never_violation': '7c83edfa2756bf10',
 'protocol.toml#example:proto_invariant_violation': '6661d339d53c9fe0',
 'protocol.toml#example:proto_inevitable_violation': '1825beedcb989470',
 'protocol.toml#example:proto_leads_to_violation': 'caef61cd7064200c',
 'security_protocol.toml#example:fail_closed_safe': '569d1f8427d31fc9',
 'security_protocol.toml#example:fail_open_violation': 'c9be1b17a3c1c14d',
 'security_protocol.toml#example:boundary_bypass_violation': '6b89481012495587',
 'security_protocol.toml#example:ttl_replay_safe': '4a9d54213bb9f1ae',
 'security_protocol.toml#example:ttl_replay_violation': 'e201d24df97e1fd7',
 'security_protocol.toml#example:info_flow_safe': '25f03405e1a8175c',
 'security_protocol.toml#example:info_flow_leak_violation': '3f261082ae0dfb74',
 'security_protocol.toml#example:revocation_converges_safe': '0c6958ef1a4d6d42',
 'security_protocol.toml#example:revocation_stalled_violation': 'c9b1fe163d32068c',
 'state_machine.toml#example:sm_induction_verified': '45ee24b4fec1116e',
 'state_machine.toml#example:sm_never_violation': '6bdde95041457d80',
 'state_machine.toml#example:sm_invariant_violation': '72e1f725f9dcf75e',
 'state_machine.toml#example:sm_inevitable_violation': '5b69157a0dc9c6f3',
 'state_machine.toml#example:sm_leads_to_violation': '7917381b26ecf808',
 'workflow.toml#example:workflow_verified': '9c3b47d0383a54dd',
 'workflow.toml#example:workflow_forbid_state_violation': '38e36b956094718d',
 'workflow.toml#example:workflow_forbid_flag_violation': '48fd47bf2e497602',
 'workflow.toml#example:workflow_require_before_violation': '84cf13c81182937c',
 'workflow.toml#example:workflow_separate_violation': '3b67726f0891317d',
 'workflow.toml#example:workflow_eventually_state_violation': 'e0e11f307f60838c',
 'workflow.toml#example:workflow_eventually_reach_violation': 'eb531b1ff471624e',
 'order_flow.toml#example:order_safe_bmc': '00bdb7b052ca1c51',
 'order_flow.toml#example:order_negative_balance_violation': 'c07e843b0a3e83de',
 'order_flow.toml#example:order_unsafe_bmc': 'fa7e4f8e60aebe60',
 'order_flow.toml#example:order_liveness_ok': 'cef614c8355d55bc',
 'order_flow.toml#example:order_starvation_lasso': '3949512f613dd822',
 'peterson_dsl.toml#example:peterson_mutex_induction': 'e98e5e84d7f07349',
 'peterson_dsl.toml#example:peterson_mutex_violation': '36cef23f45e0520f',
 'peterson_dsl.toml#example:peterson_starvation_freedom': 'd9a5c606375eeb05',
 'peterson_dsl.toml#example:peterson_unfair_starvation': 'c77ff59a15b14024',
 'approval_declarative.toml#example:classic_safe': '7d59662d147f2b57',
 'approval_declarative.toml#example:classic_unsafe_deny': 'aaa2bfd359149b0f',
 'approval_declarative.toml#example:user_mode_sod_verified': 'e2cea9caf22a499b',
 'approval_declarative.toml#example:user_mode_sod_violation': '781e26620062eb64',
 'approval_declarative.toml#example:vacuous_assume': 'b73c39d2e5941787'}
EXPECTED_DECL_GATE = {'cluster.toml': [True, 'cluster', 12, 12, []],
 'config_policy.toml': [True, 'config_policy', 10, 10, []],
 'db_migration.toml': [True, 'db_migration', 8, 8, []],
 'protocol.toml': [True, 'protocol', 5, 5, []],
 'security_protocol.toml': [True, 'security_protocol', 9, 9, []],
 'state_machine.toml': [True, 'state_machine', 5, 5, []],
 'workflow.toml': [True, 'workflow', 7, 7, []],
 'order_flow.toml': [True, 'order_flow', 5, 5, []],
 'peterson_dsl.toml': [True, 'peterson_dsl', 4, 4, []],
 'approval_declarative.toml': [True, 'approval_declarative', 5, 5, []]}
EXPECTED_REVIEW = {'inf_timeout': ['VERIFIED', 'declarative_tv_explore'],
 'ind': ['VERIFIED', 'declarative_tv_explore'],
 'inc': ['INCONCLUSIVE', 'none'],
 'vac2': ['VACUOUS', 'none'],
 'm6_forall': ['VERIFIED', 'declarative_tv_explore'],
 'fail_gate': [False, ["custom macro 'dead' is not exercised by any passing [[examples]] entry"]]}


class CargoDagTest(unittest.TestCase):
    def test_cargo_dag_isolation_and_zero_external_crates(self) -> None:
        proc = subprocess.run(
            ["cargo", "metadata", "--manifest-path", str(REPO / "xiryu-forge-rs/Cargo.toml"), "--format-version", "1"],
            capture_output=True, text=True, check=True,
        )
        meta = json.loads(proc.stdout)
        ws = set(meta["workspace_members"])
        pkgs = {p["name"]: p for p in meta["packages"] if p["id"] in ws}
        ext = [p["name"] for p in meta["packages"] if p["id"] not in ws]
        self.assertEqual(ext, [], f"unexpected external crates: {ext}")
        self.assertEqual({d["name"] for d in pkgs["xiryu-decl-xry"]["dependencies"]}, {"xiryu-decl-ir"})
        self.assertEqual({d["name"] for d in pkgs["xiryu-decl-semantics"]["dependencies"]}, {"xiryu-decl-ir"})


class DeclCompileTest(unittest.TestCase):
    def test_decl_compile_pins_xry_and_semantics(self) -> None:
        """Path A `.xry` + Path B semantics + mode / steps / used macros of every schema example, by digest
        (the outputs both engines produced byte for byte before Phase 1b); a SPEC ERROR example raises
        with its `expect_error` text."""
        got = {}
        for schema_path in ALL_SCHEMAS:
            schema = dd.load_declarative_schema(schema_path)
            for ex in schema.examples:
                sname = f"{schema_path.name}#example:{ex.name}"
                with self.subTest(example=sname):
                    if ex.expect == "SPEC ERROR":
                        with self.assertRaises(bc.XrySpecError) as cm:
                            rust_bridge.decl_compile_rust(schema_path, ex.spec, base_dir=schema_path.parent,
                                                          source_name=sname, forge_bin_path=forge_bin())
                        if ex.expect_error:
                            self.assertIn(ex.expect_error, str(cm.exception))
                        with self.assertRaises(bc.XrySpecError) as wrapped:
                            dd.parse_declarative_spec(schema, ex.spec, base_dir=schema_path.parent, source_name=sname)
                        self.assertEqual(str(wrapped.exception), str(cm.exception))
                        got[sname] = "SPEC ERROR"
                        continue
                    res = rust_bridge.decl_compile_rust(schema_path, ex.spec, base_dir=schema_path.parent,
                                                        source_name=sname, forge_bin_path=forge_bin())
                    self.assertNotIn("metadata", res)
                    got[sname] = _digest(res)
                    spec = dd.parse_declarative_spec(schema, ex.spec, base_dir=schema_path.parent, source_name=sname)
                    self.assertEqual(_digest(vars(spec)), got[sname])
        self.assertEqual(got, EXPECTED_DECL_COMPILE)


class DeclGateTest(unittest.TestCase):
    def test_decl_gate_reports(self) -> None:
        for schema_path in ALL_SCHEMAS:
            with self.subTest(schema=schema_path.name):
                report = native_gate(schema_path)
                got = [report["passed"], report["domain"], report["examples_total"], report["examples_passed"],
                       report["failures"]]
                self.assertEqual(got, EXPECTED_DECL_GATE[schema_path.name])

    def test_standalone_cli_decl_gate_and_check_without_python(self) -> None:
        gate = run_exe(forge_bin(), ["decl-gate", "workflow"])
        self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)
        self.assertIn("Declarative gate PASSED: workflow", gate.stdout)
        with tempfile.TemporaryDirectory() as td:
            emit_p = Path(td) / "emitted.xry"
            chk = run_exe(forge_bin(), ["decl-check", "--domain", REPO / "examples/declarative/order_flow.toml",
                                        "--emit-xry", emit_p, REPO / "examples/declarative/order_safe.dsl"])
            self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
            self.assertIn("[xiryu] Result: VERIFIED", chk.stdout)
            self.assertIn("[xiryu] Assurance:", chk.stdout)
            self.assertIn("mode bmc", emit_p.read_text(encoding="utf-8"))
            # VACUOUS exits 3, invalid CLI flags exit 2
            vac = Path(td) / "vac.dsl"
            vac.write_text("mode bmc\nsteps 1\nstates a, b\ninitial a\nassume false\ntransition go: a -> b\n"
                           "never state == b\n", encoding="utf-8")
            p = run_exe(forge_bin(), ["decl-check", "--domain", "state_machine", vac])
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertIn("[xiryu] Result: VACUOUS", p.stdout)
            self.assertIn("[xiryu] Assurance: none (not a verdict)", p.stdout)
            for flag, val in (("--max-states", "abc"), ("--threads", "xyz")):
                p = run_exe(forge_bin(), ["decl-check", "--domain", "state_machine", flag, val, vac])
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)


class DeclReviewRegressionTest(unittest.TestCase):
    def test_review_blocker_and_major_regressions(self) -> None:
        cad, kern = _tools()
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # B2: a duplicate state target with `do next.state == ...` is a SPEC ERROR.
            b2_toml = td_p / "b2.toml"
            b2_toml.write_text('[domain]\nname = "b2"\nextends = "state_machine"\n', encoding="utf-8")
            with self.assertRaises(bc.XrySpecError):
                rust_bridge.decl_check_rust(
                    b2_toml, "mode bmc\nsteps 2\nstates s0, s1, s2\ninitial s0\n"
                    "transition go: s0 -> s1 do next.state == s2\nforbid state == s1\n",
                    cad, kern, base_dir=td_p, source_name="b2.dsl", forge_bin_path=forge_bin())

            # B3: i64 addition overflow does not wrap.
            b3_toml = td_p / "b3.toml"
            b3_toml.write_text('[domain]\nname = "b3"\nextends = "state_machine"\n[features]\nints = true\n',
                               encoding="utf-8")
            b3 = td_p / "b3.dsl"
            b3.write_text("mode bmc\nsteps 1\nstates s0, s1\ninitial s0\nint v 2..2\ntransition go: s0 -> s1\n"
                          "forbid v + 9223372036854775807 > 1\n", encoding="utf-8")
            self.assertEqual(dd.verify_declarative_specs(b3_toml, [b3])[0][1].status, "VIOLATION")

            # Issue #11 / M4: +inf --reference-timeout is allowed; nan, negative and -inf are rejected everywhere.
            ok = td_p / "ok.dsl"
            ok.write_text("mode bmc\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\nnever false\n",
                          encoding="utf-8")
            r = dd.verify_declarative_specs(STATE_MACHINE, [ok], reference_timeout=float("inf"))[0][1]
            self.assertEqual([r.status, r.assurance], EXPECTED_REVIEW["inf_timeout"])
            for bad_t, bad_str in ((float("nan"), "nan"), (-1.0, "-1"), (float("-inf"), "-inf")):
                with self.subTest(reference_timeout=bad_str):
                    _, _, err = dd.verify_declarative_specs(STATE_MACHINE, [ok], reference_timeout=bad_t)[0]
                    self.assertIsInstance(err, runner.XiryuError)
                    with self.assertRaises(rust_bridge.ToolError):
                        rust_bridge.decl_check_rust(STATE_MACHINE, ok.read_text(encoding="utf-8"), cad, kern,
                                                    reference_timeout_s=bad_t, forge_bin_path=forge_bin())
                    p = run_native(["check", "--domain", "state_machine", "--reference-timeout", bad_str, ok])
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                    p = run_exe(forge_bin(), ["decl-check", "--domain", "state_machine", "--cadical", cad,
                                              "--kernel", kern, "--reference-timeout", bad_str, ok])
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)

            # Verdicts and assurance in each mode.
            for name, text in (
                ("ind", "mode induction\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\n"
                        "invariant state == s0 or state == s1\n"),
                ("inc", "mode induction\nsteps 0\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\ninvariant state == s0\n"),
                ("vac2", "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\nassume false\ntransition go: s0 -> s1\n"
                         "never state == s1\n"),
                # `var forall` with pools=false is accepted.
                ("m6_forall", "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\nvar forall\n"
                              "transition go: s0 -> s1 do next.forall\nforbid not forall and state == s1\n"),
            ):
                with self.subTest(spec=name):
                    sp = td_p / f"{name}.dsl"
                    sp.write_text(text, encoding="utf-8")
                    r = dd.verify_declarative_specs(STATE_MACHINE, [sp])[0][1]
                    self.assertEqual([r.status, r.assurance], EXPECTED_REVIEW[name])

            # A failing gate reports its failures.
            fail_gate = td_p / "fail_gate.toml"
            fail_gate.write_text(
                '[domain]\nname = "fail_gate"\nextends = "state_machine"\n'
                '[properties.dead]\nkind = "forbid"\nparams = [{name = "s", type = "state"}]\nexpr = "state == {s}"\n'
                '[[examples]]\nname = "v"\nexpect = "VERIFIED"\n'
                'spec = "mode bmc\\nsteps 1\\nstates s0, s1\\ninitial s0\\ntransition go: s0 -> s0\\nforbid state == s1"\n'
                '[[examples]]\nname = "bad"\nexpect = "VIOLATION"\n'
                'spec = "mode bmc\\nsteps 1\\nstates s0, s1\\ninitial s0\\ntransition go: s0 -> s1\\nforbid state == s1"\n',
                encoding="utf-8",
            )
            rep = native_gate(fail_gate)
            self.assertEqual([rep["passed"], rep["failures"]], EXPECTED_REVIEW["fail_gate"])

            # M2: `[[examples]]` followed by `[examples.meta]` is valid TOML.
            aot = td_p / "aot_ok.toml"
            aot.write_text('[domain]\nname = "aot_ok"\nextends = "state_machine"\n'
                           '[[examples]]\nname = "v"\nexpect = "VERIFIED"\n'
                           'spec = "mode bmc\\nsteps 1\\nstates s0, s1\\ninitial s0\\ntransition go: s0 -> s0\\nnever state == s1"\n'
                           '[examples.meta]\nnote = "ok"\n', encoding="utf-8")
            rust_bridge.decl_compile_rust(aot, "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s0\n"
                                          "never state == s1\n", forge_bin_path=forge_bin())
            # M6: a transition name containing `__` is rejected.
            with self.assertRaises(bc.XrySpecError):
                rust_bridge.decl_compile_rust(STATE_MACHINE, "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\n"
                                              "transition a__b: s0 -> s1\nforbid state == s1\n", forge_bin_path=forge_bin())
            # M2: TOML validation (`0_6_4`, `\u` + non-ASCII, inline array + `[[a]]` are rejected).
            for body in (
                '[domain]\nname = "bad_num"\nextends = "state_machine"\n[limits]\nmax_steps = 0_6_4\n',
                '[domain]\nname = "bad_uni"\ndesc = "\\uあ123"\nextends = "state_machine"\n',
                'examples = []\n[domain]\nname = "bad_aot"\nextends = "state_machine"\n[[examples]]\nname = "x"\n'
                'expect = "VERIFIED"\nspec = ""\n',
            ):
                with self.subTest(toml=body.splitlines()[1]):
                    bad = td_p / "bad_toml.toml"
                    bad.write_text(body, encoding="utf-8")
                    p = run_native(["domain", "check", bad])
                    self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
                    self.assertIn("[xiryu] ERROR: invalid TOML in ", p.stderr)

            # Issue #11: --auto-steps progress on stderr, natively and from the standalone forge.
            auto = td_p / "auto_step.dsl"
            auto.write_text("mode ltl_complete\nsteps 1\nstates s0, s1\ninitial s0\n"
                            "transition go: s0 -> s1\ntransition stay: s1 -> s1\neventually state == s1\n", encoding="utf-8")
            progress = "[xiryu] steps=1: VACUOUS (fair_run), trying steps=2...\n"
            p = run_native(["check", "--domain", "state_machine", "--auto-steps", "4", auto])
            self.assertEqual((p.returncode, p.stderr), (0, progress), p.stdout)
            p = run_exe(forge_bin(), ["decl-check", "--domain", "state_machine", "--cadical", cad, "--kernel", kern,
                                      "--auto-steps", "4", auto])
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(progress, p.stderr)

            # SPEC ERROR wording and file name.
            p = run_native(["check", "--domain", "examples/declarative/peterson_dsl.toml",
                            "examples/declarative/peterson_model.dsl"])
            self.assertEqual((p.returncode, p.stdout, p.stderr), (
                2, "", "[xiryu] SPEC ERROR: peterson_model.dsl: `mode ltl_complete` requires at least one liveness "
                       "property (`eventually` / `always_eventually`)\n"))


if __name__ == "__main__":
    unittest.main()
