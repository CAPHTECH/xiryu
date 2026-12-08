"""Tests for `xiryu meta --domain` (`xiryu-forge/declarative_meta.py`)."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
        # 1. Bounded `bmc` mode reports bounded wording (`within <steps> steps`)
        dead_branch_bmc = """mode bmc
horizon 4
states s0, d2_t1, s2
initial s0
flags ok

transition go_dead: s0 -> d2_t1 set ok
transition after_dead: d2_t1 -> s2
assume state == d2_t1 -> false
forbid_state s2
"""
        proc_warn = self._run_spec_meta("workflow", dead_branch_bmc)
        self.assertEqual(proc_warn.returncode, 0, proc_warn.stdout + proc_warn.stderr)
        self.assertIn("[meta] Reachability warnings:", proc_warn.stdout)
        self.assertIn("DEAD STATE (within 4 steps): d2_t1 not reached within BMC bound", proc_warn.stdout)
        self.assertIn("DEAD STATE (within 4 steps): s2 not reached within BMC bound", proc_warn.stdout)
        self.assertIn("DEAD ACTION (within 4 steps): go_dead never fires within BMC bound", proc_warn.stdout)
        self.assertIn("DEAD ACTION (within 4 steps): after_dead never fires within BMC bound", proc_warn.stdout)
        self.assertNotIn("is unreachable", proc_warn.stdout)
        self.assertNotIn("can never fire", proc_warn.stdout)

        proc_strict = self._run_spec_meta("workflow", dead_branch_bmc, "--strict")
        self.assertEqual(proc_strict.returncode, 1, proc_strict.stdout + proc_strict.stderr)
        self.assertIn("FAIL: DEAD STATE (within 4 steps): d2_t1 not reached within BMC bound", proc_strict.stdout)

        proc_noreach = self._run_spec_meta("workflow", dead_branch_bmc, "--no-reachability")
        self.assertEqual(proc_noreach.returncode, 0, proc_noreach.stdout + proc_noreach.stderr)
        self.assertIn("Reachability: skipped (--no-reachability)", proc_noreach.stdout)
        self.assertNotIn("DEAD STATE", proc_noreach.stdout)

        # 2. Non-`bmc` (`induction`) mode reports absolute `is unreachable` / `can never fire`
        dead_branch_ind = """mode induction
steps 1
states s0, d2_t1, s2
initial s0
transition go_dead: s0 -> d2_t1
transition after_dead: d2_t1 -> s2
assume state == d2_t1 -> false
never state == s2
"""
        proc_ind = self._run_spec_meta("state_machine", dead_branch_ind)
        self.assertEqual(proc_ind.returncode, 0, proc_ind.stdout + proc_ind.stderr)
        self.assertIn("DEAD STATE: d2_t1 is unreachable", proc_ind.stdout)
        self.assertIn("DEAD ACTION: go_dead can never fire", proc_ind.stdout)

        proc_ind_strict = self._run_spec_meta("state_machine", dead_branch_ind, "--strict")
        self.assertEqual(proc_ind_strict.returncode, 1, proc_ind_strict.stdout + proc_ind_strict.stderr)
        self.assertIn("FAIL: DEAD STATE: d2_t1 is unreachable", proc_ind_strict.stdout)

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
        # Default mode exits 1 on unallowed SURVIVED (matching `.xry` `meta` parity).
        proc = self._run_spec_meta("workflow", spec)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("[meta] PASS (caught):", proc.stdout)
        self.assertIn("[drop guard conjunct: ok]", proc.stdout)
        self.assertIn("[meta] WARN (survived -> VERIFIED):", proc.stdout)
        self.assertIn("[drop guard conjunct: extra]", proc.stdout)

        # Strict mode also fails because `[drop guard conjunct: extra]` survived.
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
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(
            "[meta] ASSUME-REQUIRED (review: removing 'assume' exposes VIOLATION — verify assumption holds in reality): "
            "'k8s_ext.dsl:2: assume not has_public_ingress  [remove assume]'",
            proc.stdout,
        )
        self.assertIn("[meta] PASS (caught): 'k8s_ext.dsl:2: assume not has_public_ingress  [flip config: has_public_ingress]'", proc.stdout)
        self.assertIn("[meta] PASS (caught): 'k8s_ext.dsl:6: assume cfg_web_replicas == 3  [degrade cfg_web_replicas: 3 -> 2]'", proc.stdout)
        self.assertIn("[meta] WARN (survived -> VERIFIED): 'k8s_ext.dsl:4: assume not has_loadbalancer  [flip config: has_loadbalancer]'", proc.stdout)
        self.assertIn("caught=2 assume_required=2 survived=2", proc.stdout)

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
        self.assertEqual(proc_c.returncode, 1, proc_c.stdout + proc_c.stderr)
        self.assertIn("[meta] ASSUME-REQUIRED", proc_c.stdout)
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
# meta:allow-redundant
assume not has_a
# meta:allow-redundant
assume not has_b
# meta:allow-redundant
assume has_a -> has_b
forbid has_a
"""
        proc = self._run_spec_meta("config_policy", spec)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[meta] VACUOUS (not counted as caught):", proc.stdout)
        self.assertIn("flip config: has_a", proc.stdout)
        self.assertIn("vacuous=1", proc.stdout)
        self.assertIn("survived=0", proc.stdout)
        self.assertNotIn("PASS (caught): 'spec.dsl:6: assume not has_a  [flip config: has_a]'", proc.stdout)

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
        # Peterson safety has 4 survived action guards -> default exit 1.
        self.assertEqual(proc_no_depth.returncode, 1, proc_no_depth.stdout + proc_no_depth.stderr)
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
        self.assertEqual(proc_depth.returncode, 1, proc_depth.stdout + proc_depth.stderr)
        self.assertIn("caught=6", proc_depth.stdout)
        self.assertIn("survived=4", proc_depth.stdout)
        self.assertIn("inconclusive=0", proc_depth.stdout)

    def test_shipped_infra_examples_under_meta_domain(self):
        proc_outbox = run_cli("meta", "--domain", "cluster", "examples/infra/outbox_network_safe.dsl")
        self.assertEqual(proc_outbox.returncode, 1, proc_outbox.stdout + proc_outbox.stderr)
        self.assertIn("[meta] Base spec: VERIFIED", proc_outbox.stdout)
        self.assertIn("[meta] Summary: total=8", proc_outbox.stdout)

        proc_rolling = run_cli("meta", "--domain", "cluster", "examples/infra/rolling_deploy_safe.dsl")
        self.assertEqual(proc_rolling.returncode, 1, proc_rolling.stdout + proc_rolling.stderr)
        self.assertIn("[meta] Base spec: VERIFIED", proc_rolling.stdout)
        # Pool action `begin_upgrade(n in nodes)` must mutate as 1 logical unit, not 3x.
        self.assertIn("[meta] Summary: total=8", proc_rolling.stdout)
        self.assertIn("caught=1", proc_rolling.stdout)

        proc_k8s = run_cli(
            "meta", "--domain", "config_policy", "--verify-mutants-tv", "examples/infra/k8s_policy_safe.dsl"
        )
        self.assertEqual(proc_k8s.returncode, 1, proc_k8s.stdout + proc_k8s.stderr)
        self.assertIn("[meta] Base spec: VERIFIED", proc_k8s.stdout)
        self.assertIn("caught=7", proc_k8s.stdout)
        self.assertIn("assume_required=7", proc_k8s.stdout)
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

    def test_assume_required_classification_and_exit_parity_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            schema_p = td_p / "assume_dom.toml"
            schema_p.write_text(
                """
[domain]
name = "assume_dom"
extends = "state_machine"

[features]
flags_init_false = false

[properties.req_ok]
kind = "assume"
params = [{ name = "s", type = "state" }, { name = "f", type = "flag" }]
expr = "state == {s} -> {f}"
""",
                encoding="utf-8",
            )
            # Spec exercises `assume`, `rule`, and `kind="assume"` macro (`req_ok`), plus a real
            # `when` guard (`CAUGHT`) with zero survived mutants -> exits 0 in both default & strict.
            spec_p = td_p / "spec.dsl"
            spec_p.write_text(
                """mode bmc
steps 2
states s0, s1
initial s0
flags a, b, c, gate
init not gate
assume state == s1 -> a
rule state == s1 -> b
req_ok s1 c
transition prep: s0 -> s0 set gate
transition go: s0 -> s1 when gate
never (state == s1 and not (a and b and c and gate))
""",
                encoding="utf-8",
            )
            proc = run_cli("meta", "--domain", str(schema_p), str(spec_p))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("ASSUME-REQUIRED (review: removing 'assume' exposes VIOLATION", proc.stdout)
            self.assertIn("ASSUME-REQUIRED (review: removing 'rule' exposes VIOLATION", proc.stdout)
            self.assertIn("ASSUME-REQUIRED (review: removing 'assume macro req_ok' exposes VIOLATION", proc.stdout)
            self.assertIn("[meta] PASS (caught): 'spec.dsl:11: transition go: s0 -> s1 when gate  [drop when]'", proc.stdout)
            self.assertIn("caught=1 assume_required=3 survived=0", proc.stdout)
            self.assertEqual(proc.stdout.count("[meta] PASS (caught):"), 1)

            proc_strict = run_cli("meta", "--domain", str(schema_p), "--strict", str(spec_p))
            self.assertEqual(proc_strict.returncode, 0, proc_strict.stdout + proc_strict.stderr)

    def test_targeted_allow_redundant_vs_allow_redundant_all(self):
        # Bare `# meta:allow-redundant` must NOT exempt full `when` guard drop (`weaken_guard_drop`);
        # `# meta:allow-redundant:all` is required.
        bare_spec = """mode bmc
horizon 2
states s0, s1
initial s0
flags ok

transition prep: s0 -> s0 set ok
# meta:allow-redundant
transition go: s0 -> s1 when ok
forbid_state s0 when ok and not ok
"""
        proc_bare = self._run_spec_meta("workflow", bare_spec)
        self.assertEqual(proc_bare.returncode, 1, proc_bare.stdout + proc_bare.stderr)
        self.assertIn("WARN (survived -> VERIFIED):", proc_bare.stdout)
        self.assertIn("[drop when]", proc_bare.stdout)
        self.assertIn("survived=1 redundant_allowed=0", proc_bare.stdout)

        all_spec = bare_spec.replace("# meta:allow-redundant", "# meta:allow-redundant:all")
        proc_all = self._run_spec_meta("workflow", all_spec)
        self.assertEqual(proc_all.returncode, 0, proc_all.stdout + proc_all.stderr)
        self.assertIn("[meta] REDUNDANT (allowed):", proc_all.stdout)
        self.assertIn("survived=0 redundant_allowed=1", proc_all.stdout)

        proc_all_strict = self._run_spec_meta("workflow", all_spec, "--strict")
        self.assertEqual(proc_all_strict.returncode, 0, proc_all_strict.stdout + proc_all_strict.stderr)

    def test_reachability_budget_exceeded_fails_under_strict(self):
        with tempfile.TemporaryDirectory() as td:
            spec_p = Path(td) / "spec.dsl"
            spec_p.write_text(
                """mode bmc
horizon 3
states s0, s1, s2, s3
initial s0
flags ok
transition t1: s0 -> s1 set ok
# meta:allow-redundant:all
transition t2: s1 -> s2 when ok
transition t3: s2 -> s3
forbid_state s3 when not ok
""",
                encoding="utf-8",
            )
            with mock.patch.object(declarative_meta, "DEFAULT_REACHABILITY_MAX_STATES", 2):
                out_def = io.StringIO()
                with contextlib.redirect_stdout(out_def):
                    rc_def = declarative_meta.run_declarative_meta(spec_p, "workflow", strict=False)
                self.assertEqual(rc_def, 0, out_def.getvalue())
                self.assertIn("explicit budget exceeded", out_def.getvalue())
                self.assertIn("reachability_over_budget=1", out_def.getvalue())

                out_strict = io.StringIO()
                with contextlib.redirect_stdout(out_strict):
                    rc_strict = declarative_meta.run_declarative_meta(spec_p, "workflow", strict=True)
                self.assertEqual(rc_strict, 1, out_strict.getvalue())
                self.assertIn("FAIL: Reachability truncated", out_strict.getvalue())
                self.assertIn("reachability_over_budget=1", out_strict.getvalue())

    def test_dynamic_keywords_renamed_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            schema_p = td_p / "custom_kw.toml"
            schema_p.write_text(
                """
[domain]
name = "custom_kw"
extends = "workflow"

[features]
users = true
raw_liveness = true
fairness = true

[keywords]
steps = "bound"
states = "phases"
initial = "start_at"
assume = "fact"
transition = "step"
forbid = "ban"
""",
                encoding="utf-8",
            )
            inc_p = td_p / "inc.dsl"
            inc_p.write_text("var cfg_tls_ok\nfact cfg_tls_ok\n", encoding="utf-8")

            spec_p = td_p / "spec.dsl"
            spec_p.write_text(
                """mode ltl_complete
bound 3
include inc.dsl
phases s0, s1
start_at s0
roles r
user alice: r
flags ready, ok
var env_ready
deny alice bad_step
step bad_step: s0 -> s0 by r
step spin: s0 -> s0 by r
action prep: when not ready set ready, ok
step go: s0 -> s1 by r when ready and ok and cfg_tls_ok and env_ready havoc ready
step stay: s1 -> s1 by r
rule env_ready
weak_fair prep
weak_fair go
eventually_state s1
""",
                encoding="utf-8",
            )
            proc = run_cli("meta", "--domain", str(schema_p), "--auto-steps", "5", str(spec_p))
            out = proc.stdout
            self.assertIn("[meta] Base spec: VERIFIED", out, out + proc.stderr)
            self.assertIn("ASSUME-REQUIRED (review: removing 'fact' exposes VIOLATION", out)
            self.assertIn("ASSUME-REQUIRED (review: removing 'rule' exposes VIOLATION", out)
            self.assertIn("[flip config: cfg_tls_ok]", out)
            self.assertIn("[remove deny]", out)
            self.assertIn("[remove weak_fair]", out)
            self.assertIn("[drop guard conjunct: ready]", out)
            self.assertIn("[drop guard conjunct: ok]", out)
            self.assertIn("[drop guard conjunct: cfg_tls_ok]", out)
            self.assertIn("[drop guard conjunct: env_ready]", out)
            # `cfg_tls_ok` (flip) and `weak_fair prep` are essential (`CAUGHT`).
            self.assertIn("[meta] PASS (caught): 'inc.dsl:2: fact cfg_tls_ok  [flip config: cfg_tls_ok]'", out)
            self.assertIn("[meta] PASS (caught): 'spec.dsl:17: weak_fair prep  [remove weak_fair]'", out)

    def test_trailing_comments_and_inline_allow_redundant_in_meta(self):
        # 1. Trailing `# meta:allow-redundant` exempts guard conjunct drops and config/assume redundancy,
        #    while still catching full `[drop when]`.
        spec_inline_scoped = """mode bmc # safety mode
horizon 3 # bounded steps
states s0, s1, s2 # workflow states
initial s0 # starting state
flags ok, defense_ok # flags

transition prep: s0 -> s1 set ok, defense_ok # normal transition
transition skip_ok: s0 -> s1 set defense_ok # partial prep
transition finish: s1 -> s2 when ok and defense_ok # meta:allow-redundant (defense in depth)
forbid_state s2 when not ok # property comment
"""
        proc_scoped = self._run_spec_meta("workflow", spec_inline_scoped, "--strict")
        self.assertEqual(proc_scoped.returncode, 0, proc_scoped.stdout + proc_scoped.stderr)
        self.assertIn("[meta] REDUNDANT (allowed):", proc_scoped.stdout)
        self.assertIn("[meta] PASS (caught):", proc_scoped.stdout)
        self.assertIn("redundant_allowed=1", proc_scoped.stdout)
        self.assertIn("survived=0", proc_scoped.stdout)

        # 2. Bare trailing `# meta:allow-redundant` does NOT exempt full `[drop when]`,
        #    whereas trailing `# meta:allow-redundant:all` DOES exempt it.
        bare_trailing = """mode bmc
horizon 2
states s0, s1
initial s0
flags ok
transition prep: s0 -> s0 set ok
transition go: s0 -> s1 when ok # meta:allow-redundant
forbid_state s0 when ok and not ok
"""
        proc_bare = self._run_spec_meta("workflow", bare_trailing)
        self.assertEqual(proc_bare.returncode, 1, proc_bare.stdout + proc_bare.stderr)
        self.assertIn("survived=1 redundant_allowed=0", proc_bare.stdout)

        all_trailing = bare_trailing.replace("# meta:allow-redundant", "# meta:allow-redundant:all")
        proc_all = self._run_spec_meta("workflow", all_trailing, "--strict")
        self.assertEqual(proc_all.returncode, 0, proc_all.stdout + proc_all.stderr)
        self.assertIn("survived=0 redundant_allowed=1", proc_all.stdout)

        # 3. Trailing `#` comments on included config lines (`assume ... # comment`, `pool { ... } # comment`,
        #    `action ... => ... # meta:allow-redundant:all`) parse, mutate, and honor trailing allow-redundant.
        inc_cfg = """var has_public_ingress # exposed flag
assume not has_public_ingress # must stay false
var has_loadbalancer # unused extracted var
assume not has_loadbalancer # meta:allow-redundant
int cfg_web_replicas 0..4 # replica count
assume cfg_web_replicas == 2 # replica assumption
"""
        pol_cfg = """mode bmc # static + 1-step check
steps 1 # 1 step
include inc_cfg.dsl # load extracted config
pool pods 2 { # comment with } brace
  healthy: bool = true # comment with }
} # close pool
action touch(p in pods): p.healthy => next(p.healthy) # meta:allow-redundant:all
forbid_flag has_public_ingress # forbid public ingress
no_single_point_of_failure cfg_web_replicas # require >= 2 replicas
"""
        proc_cfg = self._run_spec_meta("config_policy", pol_cfg, "--strict", files={"inc_cfg.dsl": inc_cfg})
        self.assertEqual(proc_cfg.returncode, 0, proc_cfg.stdout + proc_cfg.stderr)
        self.assertIn("[flip config: has_public_ingress]", proc_cfg.stdout)
        self.assertIn("[degrade cfg_web_replicas: 2 -> 1]", proc_cfg.stdout)
        self.assertIn("redundant_allowed=3", proc_cfg.stdout)
        self.assertIn("survived=0", proc_cfg.stdout)

    def test_apply_effect_macro_mutations_caught_vs_survived(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            schema_p = td_p / "apply_meta.toml"
            schema_p.write_text(
                """
[domain]
name = "apply_meta"
extends = "state_machine"

[effects.mark_flag]
params = [{ name = "f", type = "flag" }]
clauses = ["set {f}"]

[effects.guarded_mark]
params = [{ name = "cond", type = "expr" }, { name = "f", type = "flag" }]
clauses = ["when {cond}", "set {f}"]
""",
                encoding="utf-8",
            )

            # 1. Spec with ONLY `apply` clauses (no direct `when`/`assume`) generates `[drop apply: ...]`
            #    and catches essential `apply` calls cleanly (exit 0 under `--strict`).
            clean_spec = td_p / "clean.dsl"
            clean_spec.write_text(
                """mode bmc
steps 3
states s0, s1, s2
initial s0
flags go_flag, ready, done
transition prep_ready: s0 -> s1 set go_flag apply mark_flag(ready)
transition prep_skip: s0 -> s1
transition finish: s1 -> s2 apply guarded_mark(go_flag, done)
never state == s2 and (not ready or not done)
""",
                encoding="utf-8",
            )
            proc_clean = run_cli("meta", "--domain", str(schema_p), "--strict", "--verify-mutants-tv", str(clean_spec))
            self.assertEqual(proc_clean.returncode, 0, proc_clean.stdout + proc_clean.stderr)
            self.assertIn("[drop apply: mark_flag(ready)]", proc_clean.stdout)
            self.assertIn("[drop apply: guarded_mark(go_flag, done)]", proc_clean.stdout)
            self.assertIn("[weaken apply guard: go_flag -> true]", proc_clean.stdout)
            self.assertIn("survived=0", proc_clean.stdout)

            # 2. Redundant `apply mark_flag(unused)` and dead guard conjunct `extra` in `apply guarded_mark(...)`
            #    both SURVIVE (`exit 1`).
            red_spec = td_p / "red.dsl"
            red_spec.write_text(
                """mode bmc
steps 3
states s0, s1, s2
initial s0
flags ready, extra, done, unused
transition prep_both: s0 -> s1 apply mark_flag(ready) apply mark_flag(extra)
transition prep_extra: s0 -> s1 apply mark_flag(extra)
transition finish: s1 -> s2 apply guarded_mark(ready and extra, done) apply mark_flag(unused)
never state == s2 and (not ready or not done)
""",
                encoding="utf-8",
            )
            proc_red = run_cli("meta", "--domain", str(schema_p), str(red_spec))
            self.assertEqual(proc_red.returncode, 1, proc_red.stdout + proc_red.stderr)
            self.assertIn("[drop apply: mark_flag(unused)]", proc_red.stdout)
            self.assertIn("[drop apply guard conjunct: extra]", proc_red.stdout)
            self.assertIn("WARN (survived -> VERIFIED):", proc_red.stdout)

    def test_phase1_declarative_property_strengthening_and_antecedent_vacuity(self):
        # 1. Reachable `done` state -> strengthening non-trivial under --strict (exit 0)
        ok_dsl = """mode bmc
steps 3
states start, approved, done
initial start
flags ok
transition approve: start -> approved set ok
transition shortcut: start -> approved
transition finish: approved -> done when ok
never state == done and not ok
"""
        p_ok = self._run_spec_meta("state_machine", ok_dsl, "--check-properties", "--strict")
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertIn("[meta] Property strengthening:", p_ok.stdout)
        self.assertIn("PASS (property non-trivial)", p_ok.stdout)

        # 2. Unreachable `paid` masked by `# meta:allow-redundant:all` on guard -> default warns (exit 0),
        #    --strict fails (exit 1), and `# meta:allow-stronger` suppresses under --strict (exit 0).
        vac_dsl = """mode bmc
steps 3
states idle, paid
initial idle
flags approved
transition pay: idle -> paid when approved and not approved # meta:allow-redundant:all
transition idle_loop: idle -> idle
never state == paid and not approved
"""
        p_warn = self._run_spec_meta("state_machine", vac_dsl, "--check-properties", "--no-reachability")
        self.assertEqual(p_warn.returncode, 0, p_warn.stdout + p_warn.stderr)
        self.assertIn("WARN (strengthened -> VERIFIED; vacuity risk)", p_warn.stdout)

        p_strict = self._run_spec_meta("state_machine", vac_dsl, "--check-properties", "--no-reachability", "--strict")
        self.assertEqual(p_strict.returncode, 1, p_strict.stdout + p_strict.stderr)
        self.assertIn("FAIL (strengthened -> VERIFIED; vacuity risk)", p_strict.stdout)

        vac_allowed = vac_dsl.replace("never state == paid and not approved", "never state == paid and not approved # meta:allow-stronger")
        p_allowed = self._run_spec_meta("state_machine", vac_allowed, "--check-properties", "--no-reachability", "--strict")
        self.assertEqual(p_allowed.returncode, 0, p_allowed.stdout + p_allowed.stderr)
        self.assertIn("STRONGER (allowed)", p_allowed.stdout)

        # 3. Declarative workflow `forbid_state` macro drop-when + counter boundary strengthening
        wf_dsl = """mode bmc
horizon 3
states draft, paid
initial draft
roles clerk
counter retries 3
transition approve: draft -> paid by clerk
forbid_state paid when retries >= 3
"""
        p_wf = self._run_spec_meta("workflow", wf_dsl, "--check-properties", "--no-reachability", "--strict")
        self.assertEqual(p_wf.returncode, 1, p_wf.stdout + p_wf.stderr)
        self.assertIn("retries >= 3 -> retries >= 2", p_wf.stdout)

        # 4. LTL antecedent failure under declarative state_machine
        ltl_vac = """mode ltl_complete
steps 3
states s0, s1
initial s0
flags trig, done
transition go: s0 -> s1 when trig set done # meta:allow-redundant:all
transition hold: s0 -> s0 # meta:allow-redundant:all
always_eventually trig -> done
"""
        p_ant = self._run_spec_meta("state_machine", ltl_vac, "--check-properties", "--no-reachability", "--strict")
        self.assertEqual(p_ant.returncode, 1, p_ant.stdout + p_ant.stderr)
        self.assertIn("antecedent failure -> unreachable trigger", p_ant.stdout)

        # 5. Declarative macro `always_eventually` (`leads_to`) strengthening + crash regression
        macro_ae_dsl = """mode ltl_complete
steps 4
states s0, s1
initial s0
flags t1, t2, done
transition set1: s0 -> s0 set t1 # meta:allow-redundant:all
transition set2: s0 -> s0 set t2 # meta:allow-redundant:all
transition finish: s0 -> s0 when t1 and t2 set done # meta:allow-redundant:all
transition idle: s0 -> s0 # meta:allow-redundant:all
weak_fair finish
leads_to t1 and t2 -> done
"""
        p_mae = self._run_spec_meta("state_machine", macro_ae_dsl, "--check-properties", "--no-reachability", "--strict")
        self.assertEqual(p_mae.returncode, 0, p_mae.stdout + p_mae.stderr)
        self.assertIn("[drop trigger conjunct: t1]", p_mae.stdout)
        self.assertIn("[drop trigger conjunct: t2]", p_mae.stdout)

        # Waived property with colon reason sets JSON `non_trivial=None` & `non_trivial_status="waived"`
        with tempfile.TemporaryDirectory() as td:
            sp_w = Path(td) / "waived.dsl"
            jp_w = Path(td) / "waived.json"
            sp_w.write_text(
                vac_dsl.replace("never state == paid and not approved", "never state == paid and not approved # meta:allow-stronger: impossible"),
                encoding="utf-8",
            )
            pw = run_cli("meta", "--domain", "state_machine", "--check-properties", "--no-reachability", "--strict", "--json-out", str(jp_w), str(sp_w))
            self.assertEqual(pw.returncode, 0, pw.stdout + pw.stderr)
            wdata = json.loads(jp_w.read_text(encoding="utf-8"))
            self.assertEqual(wdata["properties"][0]["non_trivial_status"], "waived")
            self.assertIsNone(wdata["properties"][0]["non_trivial"])

        # Precedence safety: `invariant not state == s1 and state != s1` must NOT mis-split
        prec_dsl = """mode bmc
steps 1
states s0, s1
initial s0
transition stay: s0 -> s0 # meta:allow-redundant
transition to_s1: s0 -> s1 when state == s1 # meta:allow-redundant:all
invariant not state == s1 and state != s1
"""
        p_prec = self._run_spec_meta("state_machine", prec_dsl, "--check-properties", "--no-reachability", "--strict")
        self.assertEqual(p_prec.returncode, 0, p_prec.stdout + p_prec.stderr)
        self.assertNotIn("strengthen conjunct:", p_prec.stdout)

    def test_phase2_declarative_traceability_and_json_report(self):
        dsl = """mode bmc
steps 3
states s0, s1, s2
initial s0
flags ga, gb
transition go1: s0 -> s1 when ga
transition go2: s0 -> s2 when gb
never state == s1
never state == s2
"""
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "spec.dsl"
            jp = Path(td) / "meta.json"
            sp.write_text(dsl, encoding="utf-8")
            proc = run_cli(
                "meta", "--domain", "state_machine", "--check-properties",
                "--no-reachability", "--traceability", "--traceability-json", str(jp), "--strict", str(sp),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Traceability (Constraint -> Witnessed Violated Requirements):", proc.stdout)
            self.assertIn("Traceability (Requirement -> Witnessed Protecting Constraints & Non-Triviality):", proc.stdout)
            rep = json.loads(jp.read_text(encoding="utf-8"))
            self.assertEqual(rep["domain"], "state_machine")
            self.assertEqual(rep["base_status"], "VERIFIED")
            self.assertEqual(rep["traceability_scope"], "single_counterexample_witness")
            self.assertEqual([p["id"] for p in rep["properties"]], ["F1", "F2"])
            by_id = {p["id"]: p for p in rep["properties"]}
            self.assertTrue(any("go1" in c for c in by_id["F1"]["protecting_constraints"]))
            self.assertTrue(any("go2" in c for c in by_id["F2"]["protecting_constraints"]))

    def test_phase3_declarative_liveness_support_and_flag_conflicts(self):
        ltl_dsl = """mode ltl_complete
steps 4
states s0, s1
initial s0
flags done
transition stay_s0: s0 -> s0 # meta:allow-redundant
transition go1: s0 -> s1
transition stay_s1: s1 -> s1 # meta:allow-redundant
transition go2: s1 -> s0 set done
weak_fair go1
weak_fair go2
eventually done
"""
        p_ok = self._run_spec_meta("state_machine", ltl_dsl, "--check-liveness-support", "--strict")
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertIn("[meta] Liveness support:", p_ok.stdout)
        self.assertIn("PASS (liveness-supporting -> VIOLATION)", p_ok.stdout)
        self.assertIn("REDUNDANT (allowed):", p_ok.stdout)

        # Removing `# meta:allow-redundant` makes `stay` fail under `--check-liveness-support --strict`
        p_fail = self._run_spec_meta(
            "state_machine",
            ltl_dsl.replace(" # meta:allow-redundant", ""),
            "--check-liveness-support",
            "--strict",
        )
        self.assertEqual(p_fail.returncode, 1, p_fail.stdout + p_fail.stderr)
        self.assertIn("FAIL (liveness-redundant -> VERIFIED)", p_fail.stdout)

        # VACUOUS liveness mutant (eliminates the only infinite loop at s1) is WARN/FAIL, NOT PASS
        vac_liveness_dsl = """mode ltl_complete
steps 4
states s0, s1
initial s0
transition go: s0 -> s1
transition stay_s1: s1 -> s1
eventually state == s1
"""
        p_vac_warn = self._run_spec_meta("state_machine", vac_liveness_dsl, "--check-liveness-support")
        self.assertEqual(p_vac_warn.returncode, 0, p_vac_warn.stdout + p_vac_warn.stderr)
        self.assertIn("WARN (liveness-support -> VACUOUS; fair run eliminated, not counted as supporting)", p_vac_warn.stdout)
        p_vac_strict = self._run_spec_meta("state_machine", vac_liveness_dsl, "--check-liveness-support", "--strict")
        self.assertEqual(p_vac_strict.returncode, 1, p_vac_strict.stdout + p_vac_strict.stderr)
        self.assertIn("FAIL (liveness-support -> VACUOUS; fair run eliminated, not counted as supporting)", p_vac_strict.stdout)

        # Nothing-checked guard on 0-mutant non-strengthenable spec
        zero_dsl = """mode bmc
steps 1
states s0, s1
initial s0
never state != s0
"""
        p_zero = self._run_spec_meta("state_machine", zero_dsl, "--check-properties", "--no-reachability", "--strict")
        self.assertEqual(p_zero.returncode, 1, p_zero.stdout + p_zero.stderr)
        self.assertIn("FAIL: no checks executed", p_zero.stdout)

        # Conflicting `--check-reachability` and `--no-reachability` exits 2
        p_conflict = self._run_spec_meta("state_machine", ltl_dsl, "--check-reachability", "--no-reachability")
        self.assertEqual(p_conflict.returncode, 2, p_conflict.stdout + p_conflict.stderr)
        self.assertIn("cannot combine --check-reachability and --no-reachability", p_conflict.stderr)


if __name__ == "__main__":
    unittest.main()
