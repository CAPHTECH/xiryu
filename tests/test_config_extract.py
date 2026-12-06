"""Unit and integration tests for `xiryu-forge/config_extract.py`."""
from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO

import config_extract as ce
import declarative_domain as dd
import domain_tv
from runner import XiryuError

FIXTURES_DIR = REPO / "examples/infra/fixtures"
PROTOCOL_TOML = REPO / "xiryu-forge/declarative_templates/protocol.toml"
STATE_MACHINE_TOML = REPO / "xiryu-forge/declarative_templates/state_machine.toml"


class YamlSubsetParserTest(unittest.TestCase):
    def test_empty_and_comments_only(self):
        self.assertEqual(ce.parse_yaml_docs(""), [])
        self.assertEqual(ce.parse_yaml_docs("   \n# comment\n\n  # another\n"), [])

    def test_scalars_and_comments_preservation(self):
        doc = ce.parse_yaml_docs(
            textwrap.dedent(
                """\
                # leading comment
                str_plain: nginx:1.25 # inline comment
                str_hash_nospace: foo#bar
                str_double: "hello # not comment \\"quoted\\"\\n"
                str_single: 'it''s # also literal'
                int_pos: 42
                int_zero: 0
                int_neg: -7
                bool_t: true
                bool_f: false
                null_kw: null
                null_tilde: ~
                null_empty:
                """
            )
        )
        self.assertEqual(
            doc,
            [
                {
                    "str_plain": "nginx:1.25",
                    "str_hash_nospace": "foo#bar",
                    "str_double": 'hello # not comment "quoted"\n',
                    "str_single": "it's # also literal",
                    "int_pos": 42,
                    "int_zero": 0,
                    "int_neg": -7,
                    "bool_t": True,
                    "bool_f": False,
                    "null_kw": None,
                    "null_tilde": None,
                    "null_empty": None,
                }
            ],
        )

    def test_nested_mappings_sequences_and_flow_collections(self):
        yaml_text = textwrap.dedent(
            """\
            ---
            name: demo
            same_indent_seq:
            - "80:80"
            - "443:443"
            indented_seq:
              - name: web
                ports:
                - containerPort: 8080
              - name: worker
                env: {LOG_LEVEL: info, RETRIES: 3}
            flow_list: [1, true, null, "a, b", [2, 3]]
            multiline_flow: {
              a: [10, 20],
              b: "x: y"
            }
            nested_lists:
              -
                - alpha
                - beta
            ...
            ---
            second: doc
            """
        )
        docs = ce.parse_yaml_docs(yaml_text)
        self.assertEqual(len(docs), 2)
        self.assertEqual(docs[0]["same_indent_seq"], ["80:80", "443:443"])
        self.assertEqual(
            docs[0]["indented_seq"],
            [
                {"name": "web", "ports": [{"containerPort": 8080}]},
                {"name": "worker", "env": {"LOG_LEVEL": "info", "RETRIES": 3}},
            ],
        )
        self.assertEqual(docs[0]["flow_list"], [1, True, None, "a, b", [2, 3]])
        self.assertEqual(docs[0]["multiline_flow"], {"a": [10, 20], "b": "x: y"})
        self.assertEqual(docs[0]["nested_lists"], [["alpha", "beta"]])
        self.assertEqual(docs[1], {"second": "doc"})

    def test_block_scalars(self):
        docs = ce.parse_yaml_docs(
            "script: |\n  echo hi\n  echo bye\nfolded: >-\n  one\n  two\n"
        )
        self.assertEqual(docs, [{"script": "echo hi\necho bye\n", "folded": "one two"}])

    def test_quoted_special_tokens_allowed(self):
        docs = ce.parse_yaml_docs(
            'a: "&anchor"\nb: "*alias"\nc: "!tag"\n"<<": literal\n'
        )
        self.assertEqual(
            docs,
            [{"a": "&anchor", "b": "*alias", "c": "!tag", "<<": "literal"}],
        )

    def test_rejects_unsupported_yaml_constructs_with_line_numbers(self):
        bad_cases = [
            ("anchor in value", "a: 1\nbase: &anc\n  x: 2\n", "line 2"),
            ("anchor on scalar", "x: &anc 42\n", "line 1"),
            ("alias in value", "a: 1\nb: *anc\n", "line 2"),
            ("alias in sequence", "items:\n  - ok\n  - *anc\n", "line 3"),
            ("custom tag", "secret: !vault foo\n", "line 1"),
            ("standard yaml tag", "num: !!str 123\n", "line 1"),
            ("merge key block", "a: 1\n<<: *base\n", "line 2"),
            ("merge key flow", "a: {<<: {x: 1}}\n", "line 1"),
            ("tabs for indentation", "a:\n\tb: 1\n", "line 2"),
            ("unclosed double quote", 'a: "hello\n', "line 1"),
            ("unclosed flow list", "a: [1, 2\n", "line 1"),
            ("trailing after doc end", "a: 1\n...\nb: 2\n", "line 3"),
            ("duplicate mapping key", "a: 1\na: 2\n", "line 2"),
            ("bad indentation", "a:\n    b: 1\n  c: 2\n", "line 3"),
        ]
        for label, payload, expected_line in bad_cases:
            with self.subTest(label=label):
                with self.assertRaises(XiryuError) as ctx:
                    ce.parse_yaml_docs(payload)
                self.assertIn(expected_line, str(ctx.exception))


class IdentifierSanitizerTest(unittest.TestCase):
    def test_sanitizes_and_avoids_reserved_keywords(self):
        self.assertEqual(ce._dsl_ident("Web-API.v2"), "web_api_v2")
        self.assertEqual(ce._dsl_ident("123app"), "n_123app")
        self.assertEqual(ce._dsl_ident("---"), "item")
        self.assertEqual(ce._dsl_ident("Web-API"), ce._dsl_ident("Web-API"))

        for kw in (
            "and", "or", "not", "true", "false", "next", "unchanged",
            "state", "flags", "var", "int", "assume", "init", "pool",
            "queue", "bag", "forall", "exists", "count", "enqueue",
            "dequeue", "drop", "duplicate", "when", "set", "clear",
        ):
            ident = ce._dsl_ident(kw)
            self.assertNotEqual(ident, kw)
            self.assertRegex(ident, r"^[a-z_][a-z0-9_]*$")


class ComposeExtractorTest(unittest.TestCase):
    def test_safe_and_unsafe_compose_fixtures(self):
        safe_out = ce.extract_compose((FIXTURES_DIR / "compose_safe.yml").read_text(encoding="utf-8"))
        unsafe_out = ce.extract_compose((FIXTURES_DIR / "compose_unsafe.yml").read_text(encoding="utf-8"))

        self.assertTrue(safe_out.startswith("# Generated by xiryu domain extract --format compose"))
        self.assertIn("assume not has_public_port", safe_out)
        self.assertIn("assume cfg_api_replicas == 2", safe_out)
        self.assertIn("assume svc_api_healthcheck", safe_out)
        self.assertIn("assume svc_db_healthcheck", safe_out)
        self.assertIn("assume not svc_db_public", safe_out)
        self.assertIn("assume svc_api_restart_always", safe_out)
        self.assertIn("assume svc_api_depends_on_db", safe_out)

        self.assertIn("assume has_public_port", unsafe_out)
        self.assertIn("assume cfg_api_replicas == 1", unsafe_out)
        self.assertIn("assume svc_db_public", unsafe_out)
        self.assertIn("assume not svc_db_healthcheck", unsafe_out)
        self.assertIn("assume not svc_api_restart_always", unsafe_out)
        self.assertIn("assume svc_api_depends_on_db", unsafe_out)

    def test_compose_json_port_variants_and_pools(self):
        compose_obj = {
            "services": {
                "edge": {
                    "ports": [{"target": 80, "published": 8080, "host_ip": "0.0.0.0"}],
                    "healthcheck": {"disable": True},
                    "deploy": {"replicas": 3},
                },
                "local-admin": {
                    "ports": ["[::1]:9000:9000"],
                    "restart": "always",
                },
            }
        }
        out = ce.extract_compose(json.dumps(compose_obj), max_replicas=4, emit_pools=True)
        self.assertIn("assume has_public_port", out)
        self.assertIn("assume svc_edge_public", out)
        self.assertIn("assume not svc_edge_healthcheck", out)
        self.assertIn("assume cfg_edge_replicas == 3", out)
        self.assertIn("assume not svc_local_admin_public", out)
        self.assertIn("assume svc_local_admin_restart_always", out)
        self.assertIn("pool services 2 {", out)
        self.assertIn("services[0].replicas == 3", out)

    def test_compose_collision_disambiguation_and_max_replicas(self):
        yml = "services:\n  api-1:\n    deploy:\n      replicas: 2\n  api_1:\n    deploy:\n      replicas: 1\n"
        out = ce.extract_compose(yml, max_replicas=4)
        self.assertIn("var svc_api_1_present", out)
        self.assertIn("var svc_api_1_2_present", out)

        too_many = "services:\n  web:\n    deploy:\n      replicas: 5\n"
        with self.assertRaises(XiryuError):
            ce.extract_compose(too_many, max_replicas=4)


class K8sExtractorTest(unittest.TestCase):
    def test_safe_and_unsafe_k8s_fixtures(self):
        safe_out = ce.extract_k8s((FIXTURES_DIR / "k8s_deploy_safe.yml").read_text(encoding="utf-8"))
        unsafe_out = ce.extract_k8s((FIXTURES_DIR / "k8s_deploy_unsafe.yml").read_text(encoding="utf-8"))

        self.assertIn("assume not has_loadbalancer", safe_out)
        self.assertIn("assume not has_nodeport", safe_out)
        self.assertIn("assume not has_public_ingress", safe_out)
        self.assertIn("assume has_network_policy", safe_out)
        self.assertIn("assume default_deny_ingress", safe_out)
        self.assertIn("assume has_pdb", safe_out)
        self.assertIn("assume cfg_web_api_replicas == 3", safe_out)
        self.assertIn("assume cfg_web_api_max_unavailable == 1", safe_out)
        self.assertIn("assume cfg_web_api_has_pdb", safe_out)
        self.assertIn("assume cfg_web_api_pdb_min_available == 2", safe_out)

        self.assertIn("assume has_loadbalancer", unsafe_out)
        self.assertIn("assume has_public_ingress", unsafe_out)
        self.assertIn("assume not has_network_policy", unsafe_out)
        self.assertIn("assume not default_deny_ingress", unsafe_out)
        self.assertIn("assume not has_pdb", unsafe_out)
        self.assertIn("assume cfg_web_api_replicas == 1", unsafe_out)

    def test_k8s_list_statefulset_nodeport_pct_and_pools(self):
        k8s_list = {
            "apiVersion": "v1",
            "kind": "List",
            "items": [
                {
                    "apiVersion": "apps/v1",
                    "kind": "StatefulSet",
                    "metadata": {"name": "cache"},
                    "spec": {
                        "replicas": 4,
                        "updateStrategy": {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": "25%"}},
                        "template": {"metadata": {"labels": {"app": "cache"}}},
                    },
                },
                {
                    "apiVersion": "v1",
                    "kind": "Service",
                    "metadata": {"name": "cache-np"},
                    "spec": {"type": "NodePort"},
                },
                {
                    "apiVersion": "policy/v1",
                    "kind": "PodDisruptionBudget",
                    "metadata": {"name": "cache"},
                    "spec": {"minAvailable": "50%", "selector": {"matchLabels": {"app": "cache"}}},
                },
            ],
        }
        out = ce.extract_k8s(json.dumps(k8s_list), max_replicas=4, emit_pools=True)
        self.assertIn("assume has_nodeport", out)
        self.assertIn("assume not has_loadbalancer", out)
        self.assertIn("assume has_public_ingress", out)
        self.assertIn("assume cfg_cache_replicas == 4", out)
        self.assertIn("assume cfg_cache_max_unavailable == 1", out)
        self.assertIn("assume cfg_cache_pdb_min_available == 2", out)
        self.assertIn("pool workloads 1 {", out)

        with self.assertRaises(XiryuError):
            ce.extract_k8s(json.dumps(k8s_list), max_replicas=3)

    def test_k8s_clusterip_and_allow_netpol_not_default_deny(self):
        yml = textwrap.dedent(
            """\
            apiVersion: v1
            kind: Service
            metadata:
              name: internal-svc
            spec:
              type: ClusterIP
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: allow-from-frontend
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - podSelector:
                        matchLabels:
                          role: frontend
            """
        )
        out = ce.extract_k8s(yml)
        self.assertIn("assume not has_loadbalancer", out)
        self.assertIn("assume not has_nodeport", out)
        self.assertIn("assume not has_public_ingress", out)
        self.assertIn("assume has_network_policy", out)
        self.assertIn("assume not default_deny_ingress", out)


class TerraformExtractorTest(unittest.TestCase):
    def test_safe_and_unsafe_terraform_fixtures(self):
        safe_out = ce.extract_terraform((FIXTURES_DIR / "tf_plan_safe.json").read_text(encoding="utf-8"))
        unsafe_out = ce.extract_terraform((FIXTURES_DIR / "tf_plan_unsafe.json").read_text(encoding="utf-8"))

        self.assertIn("assume not has_public_ingress", safe_out)
        self.assertIn("assume not public_db_exposed", safe_out)
        self.assertIn("assume not has_unencrypted_storage", safe_out)
        self.assertIn("assume not publicly_accessible", safe_out)
        self.assertIn("assume cfg_app_count == 2", safe_out)
        self.assertIn("assume cfg_primary_count == 1", safe_out)

        self.assertIn("assume has_public_ingress", unsafe_out)
        self.assertIn("assume public_db_exposed", unsafe_out)
        self.assertIn("assume has_unencrypted_storage", unsafe_out)
        self.assertIn("assume publicly_accessible", unsafe_out)
        self.assertIn("assume cfg_app_count == 1", unsafe_out)

    def test_terraform_ipv6_nested_modules_and_max_replicas(self):
        plan = {
            "planned_values": {
                "root_module": {
                    "resources": [],
                    "child_modules": [
                        {
                            "address": "module.edge",
                            "resources": [
                                {
                                    "address": "module.edge.aws_vpc_security_group_ingress_rule.v6",
                                    "mode": "managed",
                                    "type": "aws_vpc_security_group_ingress_rule",
                                    "name": "v6",
                                    "values": {"cidr_ipv6": "::/0", "from_port": 443, "to_port": 443},
                                },
                                {
                                    "address": "module.edge.aws_autoscaling_group.web",
                                    "mode": "managed",
                                    "type": "aws_autoscaling_group",
                                    "name": "web",
                                    "values": {"desired_capacity": 3},
                                },
                            ],
                        }
                    ],
                }
            }
        }
        out = ce.extract_terraform(json.dumps(plan), max_replicas=4, emit_pools=True)
        self.assertIn("assume has_public_ingress", out)
        self.assertIn("assume not public_db_exposed", out)
        self.assertIn("assume cfg_edge_web_count == 3", out)
        self.assertIn("pool resources 1 {", out)

        with self.assertRaises(XiryuError):
            ce.extract_terraform(json.dumps(plan), max_replicas=2)


class TopLevelApiAndDslIntegrationTest(unittest.TestCase):
    def test_detect_format_determinism_and_error_handling(self):
        self.assertEqual(ce.SUPPORTED_FORMATS, ("auto", "compose", "k8s", "terraform"))

        for fname, expected_fmt in (
            ("compose_safe.yml", "compose"),
            ("compose_unsafe.yml", "compose"),
            ("k8s_deploy_safe.yml", "k8s"),
            ("k8s_deploy_unsafe.yml", "k8s"),
            ("tf_plan_safe.json", "terraform"),
            ("tf_plan_unsafe.json", "terraform"),
        ):
            txt = (FIXTURES_DIR / fname).read_text(encoding="utf-8")
            self.assertEqual(ce.detect_format(txt), expected_fmt)
            self.assertEqual(ce.detect_format(txt, filename=fname), expected_fmt)
            a = ce.extract_config(txt, fmt="auto")
            b = ce.extract_config(txt, fmt=expected_fmt)
            self.assertEqual(a, b)

        with self.assertRaises(XiryuError):
            ce.detect_format("foo: bar\n")
        with self.assertRaises(XiryuError):
            ce.detect_format("")
        with self.assertRaises(XiryuError):
            ce.extract_config("services:\n  a: {}\n", fmt="bogus")
        with self.assertRaises(XiryuError):
            ce.extract_config("services:\n  a: {}\n", max_replicas=0)
        with self.assertRaises(XiryuError):
            ce.extract_config("services:\n  a: {}\n", max_replicas=True)

    def test_include_into_declarative_specs_static_and_dynamic(self):
        proto_schema = dd.load_declarative_schema(PROTOCOL_TOML)
        sm_schema = dd.load_declarative_schema(STATE_MACHINE_TOML)

        cases = [
            (
                "compose_safe.yml",
                "compose_unsafe.yml",
                "never has_public_port or not svc_db_healthcheck or cfg_api_replicas < 2\n",
            ),
            (
                "k8s_deploy_safe.yml",
                "k8s_deploy_unsafe.yml",
                "never has_public_ingress or not has_network_policy or not default_deny_ingress or not has_pdb or cfg_web_api_replicas < 2\n",
            ),
            (
                "tf_plan_safe.json",
                "tf_plan_unsafe.json",
                "never has_public_ingress or public_db_exposed or has_unencrypted_storage or publicly_accessible\n",
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for safe_name, unsafe_name, prop_line in cases:
                for fname, expected in ((safe_name, "VERIFIED"), (unsafe_name, "VIOLATION")):
                    extracted = ce.extract_config((FIXTURES_DIR / fname).read_text(encoding="utf-8"))
                    inc_file = tmp_dir / f"{fname}.dsl"
                    inc_file.write_text(extracted, encoding="utf-8")

                    # Static protocol spec (steps 0)
                    static_spec_txt = f"mode bmc\nsteps 0\ninclude {inc_file.name}\n{prop_line}"
                    static_spec = dd.parse_declarative_spec(
                        proto_schema, static_spec_txt, base_dir=tmp_dir, source_name="static.dsl"
                    )
                    static_sem = domain_tv.parse_semantics(dd.build_semantics(static_spec))
                    static_res = domain_tv.explore(static_sem)
                    self.assertEqual(static_res.status, expected, f"static {fname}")

                    # Dynamic state_machine spec (steps 2)
                    dyn_spec_txt = (
                        f"mode bmc\nsteps 2\nstates pending, active\ninitial pending\n"
                        f"include {inc_file.name}\n"
                        f"transition deploy: pending -> active\n"
                        f"{prop_line}"
                    )
                    dyn_spec = dd.parse_declarative_spec(
                        sm_schema, dyn_spec_txt, base_dir=tmp_dir, source_name="dynamic.dsl"
                    )
                    dyn_sem = domain_tv.parse_semantics(dd.build_semantics(dyn_spec))
                    dyn_res = domain_tv.explore(dyn_sem)
                    self.assertEqual(dyn_res.status, expected, f"dynamic {fname}")


if __name__ == "__main__":
    unittest.main()
