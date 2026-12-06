"""Tests for `xiryu meta --domain` (`xiryu-forge/declarative_meta.py`)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel, run_cli

if str(REPO / "xiryu-forge") not in sys.path:
    sys.path.insert(0, str(REPO / "xiryu-forge"))

import bmc_compiler as bc
import declarative_domain
import declarative_meta


@requires_cadical
@requires_kernel
class DeclarativeMetaTest(unittest.TestCase):
    def _run_spec_meta(
        self,
        domain: str,
        spec_text: str,
        *extra_args: str,
        files: dict[str, str] | None = None,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for name, content in (files or {}).items():
                p = tmp_path / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            spec_path = tmp_path / "spec.dsl"
            spec_path.write_text(spec_text, encoding="utf-8")
            proc = run_cli("meta", "--domain", domain, *extra_args, str(spec_path))
            # Mutator must never modify user files on disk.
            self.assertEqual(spec_path.read_text(encoding="utf-8"), spec_text)
        return proc

    def test_python_domain_and_flag_validation_errors(self):
        proc_py = run_cli("meta", "--domain", "approval_flow", "domains/approval_flow/examples/safe.dsl")
        self.assertEqual(proc_py.returncode, 2, proc_py.stdout + proc_py.stderr)
        self.assertIn("declarative .toml DSFLs only", proc_py.stderr)

        proc_unknown = run_cli("meta", "--domain", "no_such_domain_xyz", "examples/infra/k8s_policy_safe.dsl")
        self.assertEqual(proc_unknown.returncode, 2, proc_unknown.stdout + proc_unknown.stderr)
        self.assertIn("unknown domain", proc_unknown.stderr)

        proc_strict_no_dom = run_cli("meta", "--strict", "examples/poc_approval/approval.xry")
        self.assertEqual(proc_strict_no_dom.returncode, 2, proc_strict_no_dom.stdout + proc_strict_no_dom.stderr)
        self.assertIn("require --domain", proc_strict_no_dom.stderr)

    def test_base_gate_rejects_violation_vacuous_and_spec_error(self):
        proc_viol = run_cli("meta", "--domain", "config_policy", "examples/infra/k8s_policy_unsafe.dsl")
        self.assertEqual(proc_viol.returncode, 1, proc_viol.stdout + proc_viol.stderr)
        self.assertIn("[meta] Base spec: VIOLATION", proc_viol.stdout)
        self.assertIn("[meta] FAIL: Base spec must be VERIFIED", proc_viol.stdout)
        self.assertNotIn("PASS (caught)", proc_viol.stdout)

        vac_spec = """mode bmc
horizon 2
states s0, s1
initial s0
flags a
assume a
forbid_state s1
"""
        proc_vac = self._run_spec_meta("workflow", vac_spec)
        self.assertEqual(proc_vac.returncode, 3, proc_vac.stdout + proc_vac.stderr)
        self.assertIn("[meta] Base spec: VACUOUS", proc_vac.stdout)
        self.assertNotIn("PASS (caught)", proc_vac.stdout)

        bad_spec = """mode bmc
horizon 1
states s0, s1
initial unknown_state
forbid_state s1
"""
        proc_err = self._run_spec_meta("workflow", bad_spec)
        self.assertEqual(proc_err.returncode, 2, proc_err.stdout + proc_err.stderr)
        self.assertIn("SPEC ERROR:", proc_err.stderr)

    def test_reachability_catches_contradictory_turn_state_dead_branch(self):
        dead_branch_spec = """mode bmc
horizon 4
states s0, d2_t1, s2
initial s0
flags ok

transition go_dead: s0 -> d2_t1 set ok
transition after_dead: d2_t1 -> s2 when ok
assume state == d2_t1 -> false
forbid_state s2
"""
        proc_warn = self._run_spec_meta("workflow", dead_branch_spec)
        self.assertEqual(proc_warn.returncode, 0, proc_warn.stdout + proc_warn.stderr)
        self.assertIn("[meta] Reachability warnings:", proc_warn.stdout)
        self.assertIn("DEAD STATE: d2_t1 is unreachable", proc_warn.stdout)
        self.assertIn("DEAD STATE: s2 is unreachable", proc_warn.stdout)
        self.assertIn("DEAD ACTION: go_dead can never fire", proc_warn.stdout)
        self.assertIn("DEAD ACTION: after_dead can never fire", proc_warn.stdout)

        proc_strict = self._run_spec_meta("workflow", dead_branch_spec, "--strict")
        self.assertEqual(proc_strict.returncode, 1, proc_strict.stdout + proc_strict.stderr)
        self.assertIn("FAIL: DEAD STATE: d2_t1 is unreachable", proc_strict.stdout)

        proc_noreach = self._run_spec_meta("workflow", dead_branch_spec, "--no-reachability")
        self.assertEqual(proc_noreach.returncode, 0, proc_noreach.stdout + proc_noreach.stderr)
        self.assertIn("Reachability: skipped (--no-reachability)", proc_noreach.stdout)
        self.assertNotIn("DEAD STATE", proc_noreach.stdout)

    def test_when_guard_conjunct_drop_caught_vs_survived(self):
        # `skip_prep` reaches `mid_s` without `ok` (only `extra` is set), so `when ok`
        # is essential (`CAUGHT`) while `extra` is redundant (`SURVIVED`).
        spec = """mode bmc
horizon 3
states init_s, mid_s, done
initial init_s
flags ok, extra

transition prep: init_s -> mid_s set ok, extra
transition skip_prep: init_s -> mid_s set extra
transition finish: mid_s -> done when ok and extra
forbid_state done when not ok
"""
        proc = self._run_spec_meta("workflow", spec)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[meta] PASS (caught):", proc.stdout)
        self.assertIn("[drop guard conjunct: ok]", proc.stdout)
        self.assertIn("[meta] WARN (survived -> VERIFIED):", proc.stdout)
        self.assertIn("[drop guard conjunct: extra]", proc.stdout)

        # Strict mode fails because `[drop guard conjunct: extra]` survived.
        proc_strict = self._run_spec_meta("workflow", spec, "--strict")
        self.assertEqual(proc_strict.returncode, 1, proc_strict.stdout + proc_strict.stderr)
        self.assertIn("[meta] FAIL (survived -> VERIFIED):", proc_strict.stdout)

    def test_extracted_k8s_and_compose_config_flip_and_replicas(self):
        extracted_k8s = """var has_public_ingress
assume not has_public_ingress
var has_loadbalancer
assume not has_loadbalancer
int cfg_web_replicas 0..4
assume cfg_web_replicas == 3
"""
        # Policy checks `has_public_ingress` and `cfg_web_replicas >= 3`,
        # leaving `has_loadbalancer` unused (`SURVIVED`).
        policy_spec = """mode bmc
steps 0
include k8s_ext.dsl
forbid_flag has_public_ingress
forbid cfg_web_replicas < 3
"""
        proc = self._run_spec_meta("config_policy", policy_spec, files={"k8s_ext.dsl": extracted_k8s})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("k8s_ext.dsl:2: assume not has_public_ingress  [flip config: has_public_ingress]", proc.stdout)
        self.assertIn("[meta] PASS (caught): 'k8s_ext.dsl:2: assume not has_public_ingress  [flip config: has_public_ingress]'", proc.stdout)
        self.assertIn("[meta] PASS (caught): 'k8s_ext.dsl:6: assume cfg_web_replicas == 3  [degrade cfg_web_replicas: 3 -> 2]'", proc.stdout)
        self.assertIn("[meta] WARN (survived -> VERIFIED): 'k8s_ext.dsl:4: assume not has_loadbalancer  [flip config: has_loadbalancer]'", proc.stdout)

        # Compose extracted snippet: `svc_db_public` used, `svc_web_healthcheck` unused.
        extracted_compose = """var svc_db_public
assume not svc_db_public
var svc_web_healthcheck
assume svc_web_healthcheck
int cfg_db_replicas 0..4
assume cfg_db_replicas == 2
"""
        compose_policy = """mode bmc
steps 0
include compose_ext.dsl
forbid_flag svc_db_public
no_single_point_of_failure cfg_db_replicas
"""
        proc_c = self._run_spec_meta("config_policy", compose_policy, files={"compose_ext.dsl": extracted_compose})
        self.assertEqual(proc_c.returncode, 0, proc_c.stdout + proc_c.stderr)
        self.assertIn("[meta] PASS (caught): 'compose_ext.dsl:2: assume not svc_db_public  [flip config: svc_db_public]'", proc_c.stdout)
        self.assertIn("[meta] PASS (caught): 'compose_ext.dsl:6: assume cfg_db_replicas == 2  [degrade cfg_db_replicas: 2 -> 1]'", proc_c.stdout)
        self.assertIn("[meta] WARN (survived -> VERIFIED): 'compose_ext.dsl:4: assume svc_web_healthcheck  [flip config: svc_web_healthcheck]'", proc_c.stdout)

    def test_vacuous_mutant_not_counted_as_caught(self):
        # Flipping `assume not has_a` to `assume has_a` contradicts `assume has_a -> has_b`
        # + `assume not has_b`, making the mutant VACUOUS (must NOT be counted as CAUGHT).
        spec = """mode bmc
steps 0
var has_a
var has_b
assume not has_a
assume not has_b
assume has_a -> has_b
forbid has_a
"""
        proc = self._run_spec_meta("config_policy", spec)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[meta] VACUOUS (not counted as caught):", proc.stdout)
        self.assertIn("flip config: has_a", proc.stdout)
        self.assertIn("vacuous=1", proc.stdout)
        self.assertNotIn("PASS (caught): 'spec.dsl:5: assume not has_a  [flip config: has_a]'", proc.stdout)

        proc_strict = self._run_spec_meta("config_policy", spec, "--strict")
        self.assertEqual(proc_strict.returncode, 1, proc_strict.stdout + proc_strict.stderr)

    def test_allow_redundant_defense_in_depth_under_strict(self):
        spec = """mode bmc
horizon 3
states s0, s1, s2
initial s0
flags ok, defense_ok

transition prep: s0 -> s1 set ok, defense_ok
transition skip_ok: s0 -> s1 set defense_ok
# meta:allow-redundant
transition finish: s1 -> s2 when ok and defense_ok
forbid_state s2 when not ok
"""
        proc_no_ok_redundant = self._run_spec_meta("workflow", spec, "--strict")
        # `when ok` IS caught, `when defense_ok` is REDUNDANT (allowed), `drop when` is caught.
        self.assertEqual(proc_no_ok_redundant.returncode, 0, proc_no_ok_redundant.stdout + proc_no_ok_redundant.stderr)
        self.assertIn("[meta] REDUNDANT (allowed):", proc_no_ok_redundant.stdout)
        self.assertIn("[meta] PASS (caught):", proc_no_ok_redundant.stdout)
        self.assertIn("redundant_allowed=1", proc_no_ok_redundant.stdout)

        # Also test `# meta:allow-redundant` on an included `assume` line.
        inc = """var has_public_ingress
assume not has_public_ingress
# meta:allow-redundant
var has_loadbalancer
# meta:allow-redundant
assume not has_loadbalancer
"""
        pol = """mode bmc
steps 0
include inc.dsl
forbid_flag has_public_ingress
"""
        proc_inc = self._run_spec_meta("config_policy", pol, "--strict", files={"inc.dsl": inc})
        self.assertEqual(proc_inc.returncode, 0, proc_inc.stdout + proc_inc.stderr)
        self.assertIn("redundant_allowed=2", proc_inc.stdout)

    def test_bound_escalation_and_verify_mutants_tv(self):
        proc_no_depth = run_cli(
            "meta",
            "--domain",
            "examples/declarative/peterson_dsl.toml",
            "examples/declarative/peterson_safety.dsl",
        )
        self.assertEqual(proc_no_depth.returncode, 0, proc_no_depth.stdout + proc_no_depth.stderr)
        self.assertIn("inconclusive=2", proc_no_depth.stdout)
        self.assertIn("try --depth 3", proc_no_depth.stdout)

        proc_depth = run_cli(
            "meta",
            "--domain",
            "examples/declarative/peterson_dsl.toml",
            "--depth",
            "3",
            "--verify-mutants-tv",
            "--jobs",
            "2",
            "examples/declarative/peterson_safety.dsl",
        )
        self.assertEqual(proc_depth.returncode, 0, proc_depth.stdout + proc_depth.stderr)
        self.assertIn("caught=6", proc_depth.stdout)
        self.assertIn("inconclusive=0", proc_depth.stdout)

    def test_shipped_infra_examples_under_meta_domain(self):
        proc_outbox = run_cli("meta", "--domain", "cluster", "examples/infra/outbox_network_safe.dsl")
        self.assertEqual(proc_outbox.returncode, 0, proc_outbox.stdout + proc_outbox.stderr)
        self.assertIn("[meta] Base spec: VERIFIED", proc_outbox.stdout)
        self.assertIn("[meta] Summary: total=8", proc_outbox.stdout)

        proc_rolling = run_cli("meta", "--domain", "cluster", "examples/infra/rolling_deploy_safe.dsl")
        self.assertEqual(proc_rolling.returncode, 0, proc_rolling.stdout + proc_rolling.stderr)
        self.assertIn("[meta] Base spec: VERIFIED", proc_rolling.stdout)
        # Pool action `begin_upgrade(n in nodes)` must mutate as 1 logical unit, not 3x.
        self.assertIn("[meta] Summary: total=8", proc_rolling.stdout)
        self.assertIn("caught=1", proc_rolling.stdout)

        proc_k8s = run_cli(
            "meta", "--domain", "config_policy", "--verify-mutants-tv", "examples/infra/k8s_policy_safe.dsl"
        )
        self.assertEqual(proc_k8s.returncode, 0, proc_k8s.stdout + proc_k8s.stderr)
        self.assertIn("[meta] Base spec: VERIFIED", proc_k8s.stdout)
        self.assertIn("caught=12", proc_k8s.stdout)
        self.assertIn("survived=8", proc_k8s.stdout)

    def test_non_domain_xry_meta_untouched(self):
        proc = run_cli("meta", "examples/poc_approval/approval.xry")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[meta] Base spec: VERIFIED", proc.stdout)
        self.assertEqual(proc.stdout.count("[meta] PASS (caught):"), 5)

    def test_generate_mutants_handles_rule_and_assume_macro(self):
        # Directly exercise `generate_mutants` with `rule` and `kind="assume"` macro schemas
        # so mutation generation stays covered across schema shapes.
        base_schema = declarative_domain.load_declarative_schema(
            declarative_domain.TEMPLATES_DIR / "config_policy.toml"
        )
        assume_macro = declarative_domain.PropertyMacro(
            name="assume_safe_flag",
            kind="assume",
            params=(declarative_domain.PropertyParam("f", "flag"),),
            optional_when=False,
            distinct_params=(),
            expr="{f}",
        )
        kw = dict(base_schema.keywords)
        kw["rule"] = "rule"
        s2c = dict(base_schema.surface_to_canonical)
        s2c["rule"] = "rule"
        props = dict(base_schema.properties)
        props["assume_safe_flag"] = assume_macro
        synth_schema = declarative_domain.DeclarativeSchema(
            path=base_schema.path,
            name=base_schema.name,
            description=base_schema.description,
            default_mode=base_schema.default_mode,
            allowed_modes=base_schema.allowed_modes,
            default_steps=base_schema.default_steps,
            limits=base_schema.limits,
            features=base_schema.features,
            keywords=kw,
            surface_to_canonical=s2c,
            properties=props,
            own_properties=base_schema.own_properties,
            defaults_assumes=base_schema.defaults_assumes,
            defaults_forbids=base_schema.defaults_forbids,
            defaults_fair=base_schema.defaults_fair,
            examples=base_schema.examples,
        )
        text = """mode bmc
steps 0
var has_tls
rule has_tls
assume_safe_flag has_tls
forbid not has_tls
"""
        lines = [
            bc.SourceLine("spec.dsl", i + 1, ln)
            for i, ln in enumerate(text.strip().splitlines())
        ]
        # Parse using `assume` in place of `rule`/macro just to build `decl_spec.decl_by_domain`.
        base_text = "mode bmc\nsteps 0\nvar has_tls\nassume has_tls\nforbid not has_tls\n"
        decl_spec = declarative_domain.parse_declarative_spec(base_schema, base_text)
        mutants = declarative_meta.generate_mutants(
            synth_schema, decl_spec, lines, root_source_name="spec.dsl"
        )
        kinds = {m.kind for m in mutants}
        self.assertIn("remove_rule", kinds)
        self.assertIn("degrade_config_bool", kinds)
        self.assertIn("remove_assume_macro", kinds)


if __name__ == "__main__":
    unittest.main()
