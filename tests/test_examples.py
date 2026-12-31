"""Every file under examples/ run through the CLI with its exact expected outcome."""
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import (
    EXAMPLES,
    KERNEL_BIN,
    REPO,
    requires_cadical,
    requires_kernel,
    requires_tt,
    result_line,
    run_cli,
    run_xiryu,
)

# relative path -> (status, detail line or None, exit code)
CHECK_EXPECTED = {
    "poc_rbac/policy.xry": ("VERIFIED", "VERIFIED UP TO 0 STEPS (BMC)", 0),
    "poc_approval/approval.xry": ("VERIFIED", "VERIFIED UP TO 3 STEPS (BMC)", 0),
    "poc_retry/retry_limit.xry": ("VERIFIED", "INFINITE-STEP VERIFIED (k-Induction)", 0),
    # Deliberately buggy demo (see the comment in the file): review can loop forever.
    "poc_ltl/liveness_approval.xry": ("VIOLATION", None, 1),
    "poc_peterson/peterson_safety.xry": ("VERIFIED", "INFINITE-STEP VERIFIED (k-Induction)", 0),
    "poc_peterson/peterson_liveness.xry": ("VERIFIED", "INFINITE-STEP VERIFIED (complete LTL, steps=13)", 0),
    "self_verify/xiryu_arch.xry": ("VERIFIED", "VERIFIED UP TO 2 STEPS (BMC)", 0),
    "conformance/booking.xry": ("VERIFIED", "VERIFIED UP TO 6 STEPS (BMC)", 0),
}
PROVE_EXPECTED = {
    "poc_theorem/add_zero.xrytt": ["QED [add]", "QED [add_zero_left]", "QED [add_zero_right]"],
    "poc_tt_bridge/macro_laws.xrytt": [
        "QED [b2n]",
        "QED [bnot]",
        "QED [band]",
        "QED [bor]",
        "QED [bimp]",
        "QED [biff]",
        "QED [bxor]",
        "QED [add]",
        "QED [le_nat]",
        "QED [add_zero_r]",
        "QED [add_succ_r]",
        "QED [bnot_b2n_involutive]",
        "QED [de_morgan_and]",
        "QED [contrapositive]",
        "QED [workflow_require_before_law]",
        "QED [config_policy_auth_when_law]",
        "QED [protocol_invariant_strengthening]",
    ],
    "tt_universal/universal_invariants.xrytt": [
        "QED [eq_symm]",
        "QED [eq_trans]",
        "QED [cong_succ]",
        "QED [add]",
        "QED [add_zero_r]",
        "QED [add_succ_r]",
        "QED [add_assoc]",
        "QED [add_comm]",
        "QED [ledger_transfer_conservation]",
        "QED [le_nat]",
        "QED [lt_nat]",
        "QED [le_refl]",
        "QED [lt_irrefl]",
        "QED [epoch_step_strict]",
        "QED [max_nat]",
        "QED [max_zero_r]",
        "QED [max_nat_idempotent]",
        "QED [max_nat_comm]",
        "QED [max_nat_assoc]",
        "QED [le_max_left]",
        "QED [le_max_right]",
    ],
}
# Product components and manifests exercised together by tests/test_composition.py.
COMPOSITION_EXAMPLES = {
    "composition/inventory.dsl", "composition/payment.dsl", "composition/checkout.py",
    "composition/system.toml", "composition/revised.toml",
    "composition/stock.xry", "composition/payment.xry",
    "composition/checkout.json", "composition/relaxed.json",
    # Full-search cutoff and projected SAFE in test_composition_strategy.py.
    "composition/channels/channel.dsl", "composition/channels/independent.json",
    "composition/multi_vendor/app.dsl",
    "composition/multi_vendor/idp.dsl",
    "composition/multi_vendor/pay.dsl",
    "composition/multi_vendor/safe.toml",
    "composition/multi_vendor/unsafe.toml",
}
# Inputs exercised together by tests/test_refine.py.
REFINE_EXAMPLE = {"refine/design.xry", "refine/requirements.xry", "refine/map.txt"}
# Trace refinement example exercised by tests/test_trace_refine.py (`xiryu-forge/delegate.py trace refine`).
TRACE_REFINE_EXAMPLE = {
    "trace_refine/approval.xry",
    "trace_refine/obs.toml",
    "trace_refine/good.json",
    "trace_refine/self_approval.json",
    "trace_refine/unknown_status.jsonl",
    "trace_refine/approval.dsl",
    "trace_refine/obs_dsl.toml",
    "trace_refine/good_dsl.jsonl",
    "trace_refine/obs_e2e.toml",
    "trace_refine/e2e_partitioned.jsonl",
    # `trace refine --concurrent` (tests/test_trace_concurrent.py)
    "trace_refine/counter.xry",
    "trace_refine/obs_counter.toml",
    "trace_refine/counter_linearizable.jsonl",
    "trace_refine/counter_lost_update.jsonl",
}
# Logs checked by tests/test_trace_check_domain.py (`xiryu trace check --domain`) and tests/test_trace_recipes.py.
TRACE_CHECK_EXAMPLE = {
    "trace_check/approval_paid.jsonl",
    "trace_check/approval_not_audited.jsonl",
    "trace_check/approval_map.toml",
    "trace_check/approval_raw_events.jsonl",
    "trace_check/approval_cases_map.toml",
    "trace_check/approval_cases.jsonl",
    "trace_check/order_not_reserved.jsonl",
    "agent_ops/tool_call_map.toml",
    "agent_ops/tool_call_conforming.jsonl",
    "agent_ops/tool_call_bypass_violation.jsonl",
    "agent_ops/tool_call_tampered_invalid.jsonl",
    "trace_check/recipes/otel_otlp_map.toml",
    "trace_check/recipes/otel_otlp_conforms.json",
    "trace_check/recipes/otel_otlp_invalid_bypass.json",
    "trace_check/recipes/pino_map.toml",
    "trace_check/recipes/pino_allow_extra_map.toml",
    "trace_check/recipes/pino_conforms.jsonl",
    "trace_check/recipes/pino_drifted.jsonl",
    "trace_check/recipes/slog_order_map.toml",
    "trace_check/recipes/slog_order_violation.jsonl",
    "trace_check/recipes/structlog_map.toml",
    "trace_check/recipes/structlog_cases.jsonl",
    "trace_check/recipes/structlog_missing_audit.jsonl",
    "trace_check/polyglot/checkout_v1.dsl",
    "trace_check/polyglot/checkout_v2.dsl",
    "trace_check/polyglot/bff_pino_map.toml",
    "trace_check/polyglot/bff_pino.jsonl",
    "trace_check/polyglot/api_slog_map.toml",
    "trace_check/polyglot/api_slog.jsonl",
}
# Source-execution attestation example exercised by tests/test_source_attest.py (`xiryu-forge/delegate.py trace attest`).
SOURCE_ATTEST_EXAMPLE = {
    "source_attest/order.xry",
    "source_attest/obs.toml",
    "source_attest/trace.json",
    "source_attest/real.lcov",
    "source_attest/mock.lcov",
    "source_attest/harness_real.py",
    "source_attest/harness_mock.py",
    "source_attest/app/orders.py",
}
# Stdio conformance driver example exercised by tests/test_conformance.py (`xiryu conformance`).
CONFORMANCE_EXAMPLE = {
    "conformance/booking.xry",
    "conformance/obs.toml",
    "conformance/booking_impl.py",
    # Shared DSFL targets exercised by tests/test_distinguish.py.
    "conformance/differential/agree.dsl",
    "conformance/differential/agree.toml",
    "conformance/differential/driver.py",
    "conformance/differential/plan.json",
    "conformance/differential/settings.py",  # exercised by tests/test_differential_example.py
    "conformance/payment/plan.json",
    "conformance/payment/rejections.json",  # exercised by tests/test_dsfl_plan.py
    "conformance/payment/first_retry.txt",  # exercised by tests/test_dsfl_diagnose.py
    "conformance/webhook/adapter.py",
    "conformance/webhook/fixture.py",
    "conformance/webhook/binding.json",
    "conformance/webhook/obs.toml",
    "conformance/webhook/plan.json",
    "conformance/webhook/webhook.dsl",
    "conformance/payment/payment.py",
    "conformance/payment/unit.py",  # exercised by tests/test_selftest_mutation.py
    "conformance/payment/stdio_driver.py",
    "conformance/payment/payment.mjs",
    "conformance/payment/service.mjs",
    "conformance/payment/stdio_driver.mjs",
}
# Declarative DSFL examples exercised by tests/test_declarative_dsfl.py and tests/test_infra_e2e.py.
DECLARATIVE_EXAMPLES = {
    # Survivor classification exercised by tests/test_distinguish.py.
    "meta_obs/flags.toml",
    "meta_obs/mark.dsl",
    "meta_obs/visible.toml",
    "meta_obs/hidden.toml",
    "declarative/order_flow.toml",
    "declarative/order_safe.dsl",
    "declarative/order_unsafe.dsl",
    "declarative/order_liveness.dsl",
    "declarative/order_starvation.dsl",
    "declarative/peterson_dsl.toml",
    "declarative/peterson_model.dsl",
    "declarative/peterson_safety.dsl",
    "declarative/peterson_liveness.dsl",
    "declarative/approval_declarative.toml",
    # Sequence domain & step-insertion refinement exercised by xiryu-forge-rs/tests/sequence_e2e.rs.
    "declarative/sequence_flow.toml",
    "declarative/sequence_safe.dsl",
    "declarative/sequence_before.dsl",
    "declarative/sequence_after.dsl",
    "declarative/sequence_liveness.dsl",
    "declarative/sequence_step_insert_map.txt",
    # Meta-origin provenance example exercised by xiryu-forge-rs/tests/meta_origin_wiring.rs.
    "declarative/generated_meta_origin.dsl",
    "infra/rolling_deploy_safe.dsl",
    "infra/rolling_deploy_quorum.dsl",
    "infra/rolling_deploy_unsafe.dsl",
    "infra/outbox_network_safe.dsl",
    "infra/outbox_network_unsafe.dsl",
    "infra/k8s_safe_extracted.dsl",
    "infra/k8s_unsafe_extracted.dsl",
    "infra/k8s_policy_safe.dsl",
    "infra/k8s_policy_unsafe.dsl",
    "infra/tf_split_sg_extracted.dsl",
    "infra/tf_split_sg_policy.dsl",
    "db/expand_contract_safe.dsl",
    "db/expand_contract_unsafe.dsl",
    "db/write_skew_isolation_safe.dsl",
    "db/write_skew_isolation_unsafe.dsl",
    "db/soft_delete_fk_safe.dsl",
    "db/soft_delete_fk_unsafe.dsl",
    # test_api_coverage_cli.ApiCoverageCli.test_guide runs the probe with all three.
    "api/coverage/model.dsl",
    "api/coverage/obs.toml",
    "api/coverage/queue.py",
    "api/idempotent_saga_safe.dsl",
    "api/idempotent_saga_unsafe.dsl",
    "api/multitenant_bola_safe.dsl",
    "api/multitenant_bola_unsafe.dsl",
    "api/payment_v1_req.dsl",
    "api/payment_v2_design.dsl",
    "api/payment_v1_v2_map.txt",
    "api/payment_diff_obs.toml",  # exercised by test_diff.DiffTest via trace refine
    "api/payment_v2_capabilities.txt",  # exercised by test_capability.CapabilityTest
    "api/payment_v2.judgments.json",  # exercised by test_judgment.JudgmentTest
    "api/payment_webhook_ambiguity.dsl",  # exercised by test_ambiguity.AmbiguityTest
    "api/crash_between_decision.dsl",  # exercised by test_requirement_workflow_sugar.RequirementWorkflowSugarTest
    "api/payment_diff_allow.toml",  # exercised by test_diff.DiffTest via diff --allow
    "mobile/offline_sync_safe.dsl",
    "mobile/offline_sync_unsafe.dsl",
    "mobile/token_refresh_safe.dsl",
    "mobile/token_refresh_unsafe.dsl",
    "web/checkout_race_safe.dsl",
    "web/checkout_race_unsafe.dsl",
    "agent_ops/tool_approval_unsafe.dsl",
    "agent_ops/tool_approval_safe.dsl",
    "agent_ops/retry_idempotency_unsafe.dsl",
    "agent_ops/retry_idempotency_safe.dsl",
    "security/fail_open_safe.dsl",
    "security/fail_open_unsafe.dsl",
    "security/ttl_replay_safe.dsl",
    "security/ttl_replay_unsafe.dsl",
    "security/revocation_safe.dsl",
    "security/revocation_unsafe.dsl",
    "security/info_flow_safe.dsl",
    "security/info_flow_unsafe.dsl",
    "security/code_logic/bola.dsl",
    "security/code_logic/bola_obs.toml",
    "security/code_logic/bola_plan.json",
    "security/code_logic/bola_impl.py",
    "security/code_logic/bola_capabilities.txt",
    "security/code_logic/bola_trace_map.toml",
    "security/code_logic/bola_audit_ok.jsonl",
    "security/code_logic/bola_audit_bypass.jsonl",
    "security/code_logic/xiryu-contract.toml",
    "security/code_logic/coupon_toctou.xry",
    "security/code_logic/coupon_obs.toml",
    "security/code_logic/coupon_impl.py",
    "security/code_logic/bola_attest.xry",
    "security/code_logic/bola_attest_trace.json",
    "security/code_logic/bola_real.lcov",
    "security/code_logic/bola_mock.lcov",
    "security/multi_vendor/webhook_unsafe.dsl",
    "security/multi_vendor/webhook_safe.dsl",
    "security/multi_vendor/webhook_capabilities.txt",
    "security/multi_vendor/webhook_ambiguity.dsl",
    "security/multi_vendor/oauth_mixup_unsafe.dsl",
    "security/multi_vendor/oauth_mixup_safe.dsl",
    "security/multi_vendor/cb_idp.dsl",
    "security/multi_vendor/cb_pay.dsl",
    "security/multi_vendor/cb_app.dsl",
    "security/multi_vendor/cross_boundary_safe.toml",
    "security/multi_vendor/cross_boundary_unsafe.toml",
    "security/multi_vendor/cb_app_judgments.json",
    "security/multi_vendor/zombie_pii_unsafe.dsl",
    "security/multi_vendor/zombie_pii_safe.dsl",
    "security/multi_vendor/drift_v1.dsl",
    "security/multi_vendor/drift_v2.dsl",
    "security/multi_vendor/drift_allow.toml",
    "security/multi_vendor/drift_judgments_v1.json",
    "security/multi_vendor/drift_judgments_tampered.json",
    "security/multi_vendor/key_rotation_unsafe.dsl",
    "security/multi_vendor/key_rotation_safe.dsl",
    "security/governance/break_glass_safe.dsl",
    "security/governance/break_glass_unsafe.dsl",
    "security/governance/break_glass_capabilities.txt",
    "security/governance/break_glass.judgments.json",
    "security/governance/break_glass_tampered.judgments.json",
    "security/governance/break_glass_trace_map.toml",
    "security/governance/break_glass_audit_ok.jsonl",
    "security/governance/break_glass_audit_tamper.jsonl",
    "security/governance/break_glass_audit.xry",
    "security/governance/release_control_safe.dsl",
    "security/governance/release_control_unsafe.dsl",
    "security/governance/release_control_capabilities.txt",
    "security/governance/release_control.judgments.json",
    "security/governance/release_control_trace_map.toml",
    "security/governance/release_control_audit_ok.jsonl",
    "security/governance/xiryu-contract.toml",
}
# Raw CNF/DRAT pairs checked directly by the kernel.
KERNEL_EXPECTED = {
    ("poc_rbac/rbac.cnf", "poc_rbac/rbac.drat"): 0,
}
# Non-executable documents / shared include fragments / config & SQL PR extraction fixtures.
DOCS = {
    "README.md",
    "agent_ops/README.md",
    "design_debt/README.md",
    "design_debt/README.ja.md",
    "security/README.md",
    "security/code_logic/README.md",
    "security/multi_vendor/README.md",
    "security/governance/README.md",
    "security/governance/CODEOWNERS.example",
    "composition/multi_vendor/README.md",
    "api/openapi_security/README.md",
    "guard/rbac_iam_README.md",
    "trace_check/recipes/README.md",
    "trace_check/polyglot/README.md",
    "plugins/README.md",
    "poc_approval/requirements.md",
    "poc_peterson/peterson_model.xry",
    "infra/fixtures/compose_safe.yml",
    "infra/fixtures/compose_unsafe.yml",
    "infra/fixtures/k8s_deploy_safe.yml",
    "infra/fixtures/k8s_deploy_unsafe.yml",
    "infra/fixtures/tf_plan_safe.json",
    "infra/fixtures/tf_plan_unsafe.json",
    "infra/fixtures/tf_plan_split_sg.json",
    "db/sql_pr_safe/001_init.sql",
    "db/sql_pr_safe/002_expand.sql",
    "db/sql_pr_safe/003_backfill_validate.sql",
    "db/sql_pr_safe/004_contract.sql",
    "db/sql_pr_safe/releases.toml",
    "db/sql_pr_unsafe/001_init.sql",
    "db/sql_pr_unsafe/002_unsafe_drop_and_lock.sql",
    "db/sql_pr_unsafe/releases.toml",
}
# `sql_migration` (.sqlm) and `approval_flow` (.aflow) showcase specs exercised by tests/test_showcase_examples.py.
PYTHON_DSFL_EXAMPLES = {
    "db/expand_contract_safe.sqlm",
    "db/expand_contract_premature_drop_unsafe.sqlm",
    "db/backfill_null_race_unsafe.sqlm",
    "db/postgres_lock_unsafe.sqlm",
    "db/mysql_online_ddl_safe.sqlm",
    "db/mysql_missing_lock_none_unsafe.sqlm",
    "db/rollback_expand_only_safe.sqlm",
    "db/rollback_after_drop_unsafe.sqlm",
    "db/soft_delete_fk_unsafe.sqlm",
    "db/soft_delete_fk_safe.sqlm",
    "approval_flow/safe_workflow.aflow",
    "approval_flow/unsafe_pay_without_approval.aflow",
    "approval_flow/sod_self_approval_unsafe.aflow",
}
# Built-in declarative templates + expected infra example verdicts.
INFRA_TEMPLATES = ("cluster", "config_policy", "db_migration")
INFRA_CHECK_EXPECTED = {
    "infra/rolling_deploy_safe.dsl": ("cluster", "VERIFIED", 0),
    "infra/rolling_deploy_unsafe.dsl": ("cluster", "VIOLATION", 1),
    "infra/outbox_network_safe.dsl": ("cluster", "VERIFIED", 0),
    "infra/outbox_network_unsafe.dsl": ("cluster", "VIOLATION", 1),
    "infra/k8s_policy_safe.dsl": ("config_policy", "VERIFIED", 0),
    "infra/k8s_policy_unsafe.dsl": ("config_policy", "VIOLATION", 1),
    "infra/tf_split_sg_policy.dsl": ("config_policy", "VIOLATION", 1),
    "infra/rolling_deploy_quorum.dsl": ("cluster", "VERIFIED", 0),
}


# `xiryu guard` inputs (Issue #25); their verdicts are checked in tests/test_guard.py (GuardExamplesTest).
GUARD_EXAMPLES = {
    "guard/compose_safe/compose.yml",
    "guard/compose_unsafe/compose.yml",
    "guard/k8s_safe/app.yaml",
    "guard/k8s_unsafe/app.yaml",
    "guard/waivers.toml",
    "guard/custom_pack.toml",
    # OpenAPI 3.x / API Gateway `guard openapi` & `domain extract openapi` (tests/test_openapi_guard.py)
    "api/openapi_security/openapi_safe.yaml",
    "api/openapi_security/openapi_unsafe.yaml",
    "api/openapi_security/openapi_public_health.yaml",
    "api/openapi_security/waivers.toml",
    "api/openapi_security/openapi_v1.yaml",
    "api/openapi_security/openapi_v2_relaxed.yaml",
    "api/openapi_security/policy_v1.dsl",
    "api/openapi_security/policy_v2.dsl",
    # K8s RBAC & AWS IAM multi-hop escalation `guard` fixtures (tests/test_rbac_iam_guard.py)
    "guard/k8s_rbac_safe/sa_and_role.yaml",
    "guard/k8s_rbac_safe/binding.yaml",
    "guard/k8s_rbac_unsafe/sa.yaml",
    "guard/k8s_rbac_unsafe/roles.yaml",
    "guard/k8s_rbac_unsafe/bindings.yaml",
    "guard/aws_iam_safe/iam_safe.json",
    "guard/aws_iam_safe/iam_scp_blocked.json",
    "guard/aws_iam_unsafe/iam_multihop_unsafe.json",
    "guard/aws_iam_unsafe/tf_iam_plan_unsafe.json",
}

# External stdio frontend plugin examples (`--frontend-plugin`); exercised by xiryu-forge-rs/tests/frontend_plugin_wiring.rs.
PLUGIN_EXAMPLES = {
    "plugins/sample.kv",
    "plugins/sample_v2.kv",
    "plugins/tier1.toml",
    "plugins/tier1_plugin.py",
    "plugins/tier2.toml",
    "plugins/tier2_reference.py",
    "plugins/tier2_translator.py",
}

# `xiryu contract check` inputs (Issue #377); exercised in tests/test_contract_gate.py.
CONTRACT_GATE_EXAMPLES = {
    "contract_gate/xiryu-contract.toml",
    "contract_gate/payment.dsl",
    "contract_gate/capabilities.txt",
    "contract_gate/payment.judgments.json",
    "contract_gate/trace_map.toml",
    "contract_gate/payment_ok.jsonl",
}

# Design-debt walkthrough and relational DSFL examples (PR #445 / #448); exercised in tests/test_design_debt.py.
DESIGN_DEBT_EXAMPLES = {
    "design_debt/api/blind.dsl",
    "design_debt/api/current.dsl",
    "design_debt/api/impact.json",
    "design_debt/api/lookup.dsl",
    "design_debt/events/coverage.json",
    "design_debt/events/current.dsl",
    "design_debt/events/impact.json",
    "design_debt/events/lossy.dsl",
    "design_debt/events/options.json",
    "design_debt/events/reason.dsl",
    "design_debt/futures/evaluate.py",
    "design_debt/futures/information.json",
    "design_debt/futures/order.dsl",
    "design_debt/futures/order.req",
    "design_debt/futures/paths.toml",
    "design_debt/membership/impact.json",
    "design_debt/membership/map.txt",
    "design_debt/membership/overwrite.dsl",
    "design_debt/membership/reject.dsl",
    "design_debt/membership/rows.dsl",
    "design_debt/membership/v1.dsl",
    "design_debt/membership/v2.dsl",
    "design_debt/relational/map.txt",
    "design_debt/relational/options.json",
    "design_debt/relational/overwrite.toml",
    "design_debt/relational/plugin.toml",
    "design_debt/relational/reference.py",
    "design_debt/relational/reject.toml",
    "design_debt/relational/relational.py",
    "design_debt/relational/rows.toml",
    "design_debt/relational/schema.toml",
    "design_debt/relational/tenants.toml",
    "design_debt/relational/test_relational.py",
    "design_debt/relational/tier1.toml",
    "design_debt/replay.sh",
    "design_debt/scenarios/ambiguous.dsl",
    "design_debt/scenarios/designs.toml",
    "design_debt/scenarios/events.req",
    "design_debt/scenarios/expected.json",
    "design_debt/scenarios/membership.req",
    "design_debt/scenarios/outcomes.json",
    "design_debt/scenarios/payment.req",
    "design_debt/scenarios/review.py",
    "design_debt/scenarios/tenant.req",
    "design_debt/test_mutations.py",
}


class ExampleInventoryTest(unittest.TestCase):
    def test_every_example_file_has_an_expectation(self):
        found = {p.relative_to(EXAMPLES).as_posix() for p in EXAMPLES.rglob("*") if p.is_file()}
        known = (
            set(CHECK_EXPECTED)
            | set(PROVE_EXPECTED)
            | COMPOSITION_EXAMPLES
            | REFINE_EXAMPLE
            | TRACE_REFINE_EXAMPLE
            | TRACE_CHECK_EXAMPLE
            | SOURCE_ATTEST_EXAMPLE
            | CONFORMANCE_EXAMPLE
            | DECLARATIVE_EXAMPLES
            | PYTHON_DSFL_EXAMPLES
            | DOCS
            | GUARD_EXAMPLES
            | PLUGIN_EXAMPLES
            | CONTRACT_GATE_EXAMPLES
            | DESIGN_DEBT_EXAMPLES
        )
        for cnf, drat in KERNEL_EXPECTED:
            known |= {cnf, drat}
        self.assertEqual(found, known, "add new example files to the tables in this test")


@requires_cadical
@requires_kernel
class CheckExamplesTest(unittest.TestCase):
    def test_check_examples(self):
        for rel, (status, detail, code) in CHECK_EXPECTED.items():
            with self.subTest(example=rel):
                proc = run_cli("check", f"examples/{rel}")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(result_line(proc.stdout), status, proc.stdout + proc.stderr)
                self.assertEqual(proc.returncode, code)
                if detail is not None:
                    self.assertIn(f"[xiryu] Detail: {detail}", proc.stdout)
                if status == "VIOLATION":
                    self.assertIn("Counterexample Trace:", proc.stdout)

    def test_meta_approval_all_mutants_caught(self):
        proc = run_xiryu("meta", "examples/poc_approval/approval.xry")  # native only (Issue #137 P2b)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[meta] Base spec: VERIFIED", proc.stdout)
        self.assertEqual(proc.stdout.count("[meta] PASS (caught):"), 5, proc.stdout)
        self.assertNotIn("WARN", proc.stdout)
        # The rule that used to be reported redundant must now be caught.
        self.assertIn(
            "[meta] PASS (caught): 'approval.xry:16: trans next.approved -> submitted or approved'", proc.stdout
        )

    def test_ltl_example_fixed_variant_verifies(self):
        """Applying the fix described in the example's comment must yield VERIFIED (no lasso within the bound)."""
        import tempfile
        from pathlib import Path

        src = (EXAMPLES / "poc_ltl/liveness_approval.xry").read_text(encoding="utf-8")
        fixed = src.replace("next.status==review or next.status==approved", "next.status==approved")
        self.assertNotEqual(src, fixed)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "fixed.xry"
            p.write_text(fixed, encoding="utf-8")
            proc = run_cli("check", str(p))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("[xiryu] Detail: NO LASSO WITHIN 4 STEPS (bounded LTL)", proc.stdout)


@requires_tt
class ProveExamplesTest(unittest.TestCase):
    def test_prove_examples(self):
        for rel, qeds in PROVE_EXPECTED.items():
            with self.subTest(example=rel):
                proc = run_xiryu("prove", f"examples/{rel}")  # native only (Issue #137 P2b)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
                for q in qeds:
                    self.assertIn(q, proc.stdout)
                self.assertIn("VERIFIED (ALL THEOREMS QED)", proc.stdout)


@requires_kernel
class KernelExamplesTest(unittest.TestCase):
    def test_kernel_examples(self):
        for (cnf, drat), code in KERNEL_EXPECTED.items():
            with self.subTest(cnf=cnf):
                proc = subprocess.run(
                    [str(KERNEL_BIN), str(EXAMPLES / cnf), str(EXAMPLES / drat)],
                    cwd=REPO, capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "VERIFIED (UNSAT)")


@requires_cadical
@requires_kernel
class InfraExamplesTest(unittest.TestCase):
    def test_infra_templates_pass_domain_check(self):
        for tmpl in INFRA_TEMPLATES:
            with self.subTest(template=tmpl):
                proc = run_xiryu("domain", "check", tmpl)  # the declarative gate is native only (Issue #137 P2b)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(f"Declarative gate PASSED: {tmpl}", proc.stdout)

    def test_infra_examples(self):
        for rel, (dom, status, code) in INFRA_CHECK_EXPECTED.items():
            with self.subTest(example=rel, domain=dom):
                proc = run_cli("check", "--domain", dom, f"examples/{rel}")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(result_line(proc.stdout), status, proc.stdout + proc.stderr)
                self.assertEqual(proc.returncode, code)
                self.assertIn("Assurance: declarative+tv+explore", proc.stdout)

    def test_rolling_deploy_quorum_and_completion_share_one_model(self):
        """The README proves the quorum in one file and completion in another; both must model the same deploy."""
        quorum = (EXAMPLES / "infra/rolling_deploy_quorum.dsl").read_text(encoding="utf-8")
        safe = (EXAMPLES / "infra/rolling_deploy_safe.dsl").read_text(encoding="utf-8")

        def model(text):
            return text[text.index("pool nodes"):text.index("action steady")] + next(
                ln for ln in text.splitlines() if ln.startswith("action steady"))

        self.assertEqual(model(quorum), model(safe))
        self.assertIn("\nquorum_ready nodes\n", quorum)
        guard = "count(m in nodes: m.healthy) > 2"
        self.assertIn(guard, model(quorum))
        with tempfile.TemporaryDirectory() as td:
            weak = Path(td) / "weak.dsl"
            weak.write_text(quorum.replace(guard, guard.replace("> 2", "> 1")), encoding="utf-8")
            proc = run_cli("check", "--domain", "cluster", str(weak))
        self.assertEqual((result_line(proc.stdout), proc.returncode), ("VIOLATION", 1), proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
