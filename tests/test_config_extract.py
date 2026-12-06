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

    def test_blocker_b1_plain_scalar_brackets_do_not_swallow_keys(self):
        yml = textwrap.dedent(
            """\
            services:
              db:
                command: echo [
                ports:
                  - "5432:5432"
              worker:
                command: echo {unclosed
                restart: always
            """
        )
        out = ce.extract_compose(yml)
        self.assertIn("assume has_public_port", out)
        self.assertIn("assume svc_db_public", out)
        self.assertIn("assume svc_worker_restart_always", out)

        docs = ce.parse_yaml_docs(
            textwrap.dedent(
                """\
                plain_bracket: echo [hello
                plain_brace: echo {world
                seq_plain:
                  - echo [item
                  - [1, 2
                    ]
                  - env: {
                      K: "v ["
                    }
                """
            )
        )
        self.assertEqual(
            docs,
            [
                {
                    "plain_bracket": "echo [hello",
                    "plain_brace": "echo {world",
                    "seq_plain": ["echo [item", [1, 2], {"env": {"K": "v ["}}],
                }
            ],
        )

    def test_yaml_bom_apostrophes_and_ambiguous_colons(self):
        bom_yml = "\ufeffservices:\n  api:\n    command: don't fail # comment\n    deploy:\n      replicas: 2\n"
        out = ce.extract_compose(bom_yml)
        self.assertIn("assume cfg_api_replicas == 2", out)

        docs = ce.parse_yaml_docs(
            "\ufeff"
            + textwrap.dedent(
                """\
                msg: don't stop # trailing comment
                don't: 1
                quoted_single: 'it''s # not a comment'
                flow_items: [don't, won't, 'can''t # keep', 'x']
                quoted_colon: "a: b: c"
                single_colon: 'x: y: z'
                block_colon: |
                  echo a: b
                """
            )
        )
        self.assertEqual(
            docs,
            [
                {
                    "msg": "don't stop",
                    "don't": 1,
                    "quoted_single": "it's # not a comment",
                    "flow_items": ["don't", "won't", "can't # keep", "x"],
                    "quoted_colon": "a: b: c",
                    "single_colon": "x: y: z",
                    "block_colon": "echo a: b\n",
                }
            ],
        )

        for bad in (
            "a: b: c\n",
            "items:\n  - a: b: c\n",
            "items: [a: b]\n",
            "obj: {a: b: c}\n",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(XiryuError):
                    ce.parse_yaml_docs(bad)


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

    def test_rejects_control_chars_and_newlines_in_names(self):
        for bad_name in ("web\nassume false", "web\rassume false", "web\x00x", "web\t1"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(XiryuError):
                    ce._dsl_ident(bad_name)
                with self.assertRaises(XiryuError):
                    ce.extract_compose(json.dumps({"services": {bad_name: {"restart": "always"}}}))
                with self.assertRaises(XiryuError):
                    ce.extract_k8s(
                        json.dumps(
                            {
                                "apiVersion": "v1",
                                "kind": "Service",
                                "metadata": {"name": bad_name},
                                "spec": {"type": "ClusterIP"},
                            }
                        )
                    )
                with self.assertRaises(XiryuError):
                    ce.extract_k8s(
                        json.dumps(
                            {
                                "apiVersion": "apps/v1",
                                "kind": "Deployment",
                                "metadata": {"name": "web", "namespace": bad_name},
                                "spec": {"replicas": 1},
                            }
                        )
                    )
                with self.assertRaises(XiryuError):
                    ce.extract_terraform(
                        json.dumps(
                            {
                                "planned_values": {
                                    "root_module": {
                                        "resources": [
                                            {
                                                "address": "aws_instance.app",
                                                "mode": "managed",
                                                "type": "aws_instance",
                                                "name": bad_name,
                                                "values": {},
                                            }
                                        ]
                                    }
                                }
                            }
                        )
                    )

        self.assertEqual(ce._sanitize_comment("ok\nassume false\r\t!"), "ok assume false !")


class ComposeExtractorTest(unittest.TestCase):
    def test_safe_and_unsafe_compose_fixtures(self):
        safe_out = ce.extract_compose((FIXTURES_DIR / "compose_safe.yml").read_text(encoding="utf-8"))
        unsafe_out = ce.extract_compose((FIXTURES_DIR / "compose_unsafe.yml").read_text(encoding="utf-8"))

        self.assertTrue(safe_out.startswith("# Generated by xiryu.py domain extract compose <file>"))
        self.assertNotIn("--format", safe_out)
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
        with self.assertRaises(XiryuError):
            ce.extract_compose(yml, max_replicas=4)

        too_many = "services:\n  web:\n    deploy:\n      replicas: 5\n"
        with self.assertRaises(XiryuError):
            ce.extract_compose(too_many, max_replicas=4)

    def test_compose_fail_closed_network_mode_healthcheck_and_extends(self):
        host_yml = textwrap.dedent(
            """\
            services:
              db:
                image: postgres:16
                network_mode: host
                healthcheck:
                  test: ["NONE"]
              api:
                image: app:1
                healthcheck:
                  test: "NONE"
              worker:
                image: worker:1
                healthcheck:
                  interval: 10s
            """
        )
        out = ce.extract_compose(host_yml)
        self.assertIn("assume has_public_port", out)
        self.assertIn("assume svc_db_public", out)
        self.assertIn("assume not svc_db_healthcheck", out)
        self.assertIn("assume not svc_api_healthcheck", out)
        self.assertIn("assume not svc_worker_healthcheck", out)

        extends_yml = textwrap.dedent(
            """\
            services:
              api:
                extends:
                  file: base.yml
                  service: api
            """
        )
        with self.assertRaises(XiryuError):
            ce.extract_compose(extends_yml)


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
        self.assertTrue(safe_out.startswith("# Generated by xiryu.py domain extract k8s <file>"))
        self.assertNotIn("--format", safe_out)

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

    def test_k8s_ingress_host_network_and_host_port(self):
        ing_yml = textwrap.dedent(
            """\
            apiVersion: networking.k8s.io/v1
            kind: Ingress
            metadata:
              name: web-ing
            spec:
              rules:
                - host: example.com
            """
        )
        self.assertIn("assume has_public_ingress", ce.extract_k8s(ing_yml))

        default_backend_ing = textwrap.dedent(
            """\
            apiVersion: networking.k8s.io/v1
            kind: Ingress
            metadata:
              name: db-ing
            spec:
              defaultBackend:
                service:
                  name: web
            """
        )
        self.assertIn("assume has_public_ingress", ce.extract_k8s(default_backend_ing))

        host_net_yml = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: agent
            spec:
              replicas: 2
              template:
                spec:
                  hostNetwork: true
                  containers:
                    - name: agent
                      image: agent:1
            """
        )
        self.assertIn("assume has_public_ingress", ce.extract_k8s(host_net_yml))

        host_port_yml = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: proxy
            spec:
              replicas: 2
              template:
                spec:
                  containers:
                    - name: proxy
                      image: proxy:1
                      ports:
                        - containerPort: 80
                          hostPort: 80
            """
        )
        self.assertIn("assume has_public_ingress", ce.extract_k8s(host_port_yml))

    def test_k8s_rejects_unsupported_kinds_and_collisions(self):
        for kind, api_ver in (
            ("DaemonSet", "apps/v1"),
            ("Pod", "v1"),
            ("Job", "batch/v1"),
            ("CronJob", "batch/v1"),
            ("ConfigMap", "v1"),
            ("DaemonSetList", "apps/v1"),
        ):
            doc = {
                "apiVersion": api_ver,
                "kind": kind,
                "metadata": {"name": "x"},
                "spec": {},
            }
            with self.subTest(kind=kind):
                with self.assertRaises(XiryuError):
                    ce.extract_k8s(json.dumps(doc))

        # Mixed supported + unsupported kind must fail closed instead of skipping.
        mixed = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web
            spec:
              replicas: 2
            ---
            apiVersion: v1
            kind: Pod
            metadata:
              name: rogue
            spec:
              hostNetwork: true
            """
        )
        with self.assertRaises(XiryuError):
            ce.extract_k8s(mixed)

        # Sanitized name collision in K8s workloads and PDBs
        collide_workloads = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web-1
            spec:
              replicas: 2
            ---
            apiVersion: apps/v1
            kind: StatefulSet
            metadata:
              name: web_1
            spec:
              replicas: 2
            """
        )
        with self.assertRaises(XiryuError):
            ce.extract_k8s(collide_workloads)

    def test_k8s_netpol_namespace_and_allow_all_composition(self):
        # Missing default-deny in ns-b
        missing_ns = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web-a
              namespace: ns-a
            spec:
              replicas: 2
            ---
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web-b
              namespace: ns-b
            spec:
              replicas: 2
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: deny-a
              namespace: ns-a
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress: []
            """
        )
        self.assertIn("assume not default_deny_ingress", ce.extract_k8s(missing_ns))

        # Allow-all override `ingress: [{}]` in same namespace
        allow_all_override = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web-a
              namespace: ns-a
            spec:
              replicas: 2
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: deny-a
              namespace: ns-a
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress: []
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: open-a
              namespace: ns-a
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - {}
            """
        )
        self.assertIn("assume not default_deny_ingress", ce.extract_k8s(allow_all_override))

        # Rule missing `from` restriction (`ports` only) also overrides default-deny
        missing_from = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web-a
              namespace: ns-a
            spec:
              replicas: 2
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: deny-a
              namespace: ns-a
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress: []
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: allow-port-only
              namespace: ns-a
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - ports:
                    - port: 8080
            """
        )
        self.assertIn("assume not default_deny_ingress", ce.extract_k8s(missing_from))

        # Both namespaces have default-deny and only restricted `from` policies -> True
        safe_multi_ns = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web-a
              namespace: ns-a
            spec:
              replicas: 2
            ---
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web-b
              namespace: ns-b
            spec:
              replicas: 2
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: deny-a
              namespace: ns-a
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress: []
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: allow-from-gw
              namespace: ns-a
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - podSelector:
                        matchLabels:
                          role: gw
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: deny-b
              namespace: ns-b
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress: []
            """
        )
        self.assertIn("assume default_deny_ingress", ce.extract_k8s(safe_multi_ns))

    def test_k8s_pdb_effectiveness_and_statefulset_default_max_unavailable(self):
        def _pdb_case(pdb_spec: dict) -> str:
            docs = [
                {
                    "apiVersion": "apps/v1",
                    "kind": "StatefulSet",
                    "metadata": {"name": "db"},
                    "spec": {
                        "replicas": 3,
                        "template": {"metadata": {"labels": {"app": "db"}}},
                    },
                },
                {
                    "apiVersion": "policy/v1",
                    "kind": "PodDisruptionBudget",
                    "metadata": {"name": "db-pdb"},
                    "spec": {**pdb_spec, "selector": {"matchLabels": {"app": "db"}}},
                },
            ]
            return ce.extract_k8s(json.dumps({"apiVersion": "v1", "kind": "List", "items": docs}))

        # StatefulSet default maxUnavailable is 1 (not floor(3 * 0.25) = 0).
        out_min0 = _pdb_case({"minAvailable": 0})
        self.assertIn("assume cfg_db_max_unavailable == 1", out_min0)
        self.assertIn("assume not has_pdb", out_min0)
        self.assertIn("assume not cfg_db_has_pdb", out_min0)

        for non_protective in (
            {"minAvailable": "0%"},
            {"maxUnavailable": "100%"},
            {"maxUnavailable": 3},
            {"maxUnavailable": 5},
        ):
            with self.subTest(pdb=non_protective):
                out = _pdb_case(non_protective)
                self.assertIn("assume not has_pdb", out)
                self.assertIn("assume not cfg_db_has_pdb", out)

        for protective in (
            {"minAvailable": 1},
            {"minAvailable": "50%"},
            {"maxUnavailable": 1},
            {"maxUnavailable": "50%"},
        ):
            with self.subTest(pdb=protective):
                out = _pdb_case(protective)
                self.assertIn("assume has_pdb", out)
                self.assertIn("assume cfg_db_has_pdb", out)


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
        self.assertTrue(safe_out.startswith("# Generated by xiryu.py domain extract terraform <file>"))
        self.assertNotIn("--format", safe_out)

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

    def test_terraform_cidr_collapse_after_unknown_all_proto_and_azure_ranges(self):
        # 1. Union CIDR covers (0.0.0.0/1 + 128.0.0.0/1, ::/1 + 8000::/1, 0::0/0)
        split_v4_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_vpc_security_group_ingress_rule.half1",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "half1",
                            "values": {
                                "security_group_id": "sg-1",
                                "ip_protocol": "-1",
                                "cidr_ipv4": "0.0.0.0/1",
                            },
                        },
                        {
                            "address": "aws_vpc_security_group_ingress_rule.half2",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "half2",
                            "values": {
                                "security_group_id": "sg-1",
                                "ip_protocol": "-1",
                                "cidr_ipv4": "128.0.0.0/1",
                            },
                        },
                    ]
                }
            }
        }
        out_v4 = ce.extract_terraform(json.dumps(split_v4_plan))
        self.assertIn("assume has_public_ingress", out_v4)
        self.assertIn("assume public_db_exposed", out_v4)

        split_v6_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.v6",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "v6",
                            "values": {
                                "ingress": [
                                    {
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                        "ipv6_cidr_blocks": ["::/1", "8000::/1"],
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        }
        out_v6 = ce.extract_terraform(json.dumps(split_v6_plan))
        self.assertIn("assume has_public_ingress", out_v6)
        self.assertIn("assume public_db_exposed", out_v6)

        uncompressed_v6_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_vpc_security_group_ingress_rule.all_proto",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "all_proto",
                            "values": {"cidr_ipv6": "0::0/0", "ip_protocol": "-1"},
                        }
                    ]
                }
            }
        }
        out_all = ce.extract_terraform(json.dumps(uncompressed_v6_plan))
        self.assertIn("assume has_public_ingress", out_all)
        self.assertIn("assume public_db_exposed", out_all)

        # 2. Azure NSG port ranges (covering DB ports vs non-DB range)
        azure_db_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_group.nsg",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "nsg",
                            "values": {
                                "security_rule": [
                                    {
                                        "direction": "Inbound",
                                        "access": "Allow",
                                        "source_address_prefix": "*",
                                        "destination_port_range": "5430-5440",
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        }
        out_az_db = ce.extract_terraform(json.dumps(azure_db_plan))
        self.assertIn("assume has_public_ingress", out_az_db)
        self.assertIn("assume public_db_exposed", out_az_db)

        azure_non_db_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_group.nsg",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "nsg",
                            "values": {
                                "security_rule": [
                                    {
                                        "direction": "Inbound",
                                        "access": "Allow",
                                        "source_address_prefix": "Internet",
                                        "destination_port_ranges": ["80", "8000-8080"],
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        }
        out_az_web = ce.extract_terraform(json.dumps(azure_non_db_plan))
        self.assertIn("assume has_public_ingress", out_az_web)
        self.assertIn("assume not public_db_exposed", out_az_web)

        # 3. `resource_changes[*].change.after_unknown` rejects unknown security attrs, allows id/arn
        for unknown_obj in (
            {"publicly_accessible": True},
            {"encrypted": True},
            {"storage_encrypted": True},
            {"ingress": True},
            {"ingress": [{"cidr_blocks": [True]}]},
            {"cidr_blocks": [True]},
            {"ipv6_cidr_blocks": True},
            {"security_rule": [{"source_address_prefix": True}]},
        ):
            with self.subTest(after_unknown=unknown_obj):
                plan = {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_db_instance.primary",
                                    "mode": "managed",
                                    "type": "aws_db_instance",
                                    "name": "primary",
                                    "values": {"publicly_accessible": False, "storage_encrypted": True},
                                }
                            ]
                        }
                    },
                    "resource_changes": [
                        {
                            "address": "aws_db_instance.primary",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "primary",
                            "change": {"actions": ["create"], "after_unknown": unknown_obj},
                        }
                    ],
                }
                with self.assertRaises(XiryuError):
                    ce.extract_terraform(json.dumps(plan))

        # Known security attrs + unknown id/arn must pass
        ok_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_db_instance.primary",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "primary",
                            "values": {"publicly_accessible": False, "storage_encrypted": True},
                        }
                    ]
                }
            },
            "resource_changes": [
                {
                    "address": "aws_db_instance.primary",
                    "mode": "managed",
                    "type": "aws_db_instance",
                    "name": "primary",
                    "change": {
                        "actions": ["create"],
                        "after_unknown": {
                            "id": True,
                            "arn": True,
                            "publicly_accessible": False,
                            "storage_encrypted": False,
                            "ingress": [],
                        },
                    },
                }
            ],
        }
        self.assertIn("assume not publicly_accessible", ce.extract_terraform("\ufeff" + json.dumps(ok_plan)))

        # Colliding Terraform resource names rejected
        tf_collide = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_instance.app_1",
                            "mode": "managed",
                            "type": "aws_instance",
                            "name": "app-1",
                            "values": {},
                        },
                        {
                            "address": "aws_db_instance.app_1",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "app_1",
                            "values": {"storage_encrypted": True},
                        },
                    ]
                }
            }
        }
        with self.assertRaises(XiryuError):
            ce.extract_terraform(json.dumps(tf_collide))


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
