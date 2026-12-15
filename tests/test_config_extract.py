"""Unit and integration tests for `xiryu-forge/config_extract.py`."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, run_xiryu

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

    def test_block_scalar_inside_sequence_mapping_items(self):
        yaml_text = textwrap.dedent(
            """\
            items:
              - name: first
                script: |
                  echo one
                  echo two
              - script: |
                  echo alpha
                  echo beta
                name: second
              - script: >-
                  line1
                  line2
              - |
                raw seq scalar
              - empty: |
              - tail: ok
            """
        )
        docs = ce.parse_yaml_docs(yaml_text)
        self.assertEqual(
            docs,
            [
                {
                    "items": [
                        {"name": "first", "script": "echo one\necho two\n"},
                        {"script": "echo alpha\necho beta\n", "name": "second"},
                        {"script": "line1 line2"},
                        "raw seq scalar\n",
                        {"empty": ""},
                        {"tail": "ok"},
                    ]
                }
            ],
        )
        for bad in (
            "items:\n  - script: |\n      ok\n    bad: &anc 1\n",
            "items:\n  - script: |\n      ok\n    bad: a: b\n",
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

    def test_compose_include_disable_strings_depends_on_and_json_dup_keys(self):
        # Top-level `include:` must be rejected
        include_yml = textwrap.dedent(
            """\
            include:
              - base.yml
            services:
              api:
                image: app:1
            """
        )
        with self.assertRaises(XiryuError):
            ce.extract_compose(include_yml)
        with self.assertRaises(XiryuError):
            ce.extract_compose(json.dumps({"include": ["base.yml"], "services": {"api": {"image": "app:1"}}}))

        # String variants of `healthcheck.disable`
        for disable_val in ("true", "TRUE", "True", "yes", "Yes", "1", 1):
            with self.subTest(disable=disable_val):
                cfg = {
                    "services": {
                        "api": {
                            "healthcheck": {"disable": disable_val, "test": ["CMD", "curl", "localhost"]},
                        }
                    }
                }
                out = ce.extract_compose(json.dumps(cfg))
                self.assertIn("assume not svc_api_healthcheck", out)

        for non_disable in ("false", "no", "0", False):
            with self.subTest(non_disable=non_disable):
                cfg = {
                    "services": {
                        "api": {
                            "healthcheck": {"disable": non_disable, "test": ["CMD", "curl", "localhost"]},
                        }
                    }
                }
                out = ce.extract_compose(json.dumps(cfg))
                self.assertIn("assume svc_api_healthcheck", out)

        # Unknown `depends_on` target rejected (list and dict)
        for bad_deps in (["missing"], {"missing": {"condition": "service_started"}}):
            with self.subTest(depends_on=bad_deps):
                with self.assertRaises(XiryuError):
                    ce.extract_compose(
                        json.dumps({"services": {"api": {"depends_on": bad_deps}, "db": {}}})
                    )

        # Duplicate JSON keys rejected
        dup_json = '{"services": {"api": {"restart": "always"}, "api": {"restart": "no"}}}'
        with self.assertRaises(XiryuError):
            ce.extract_compose(dup_json)


class K8sExtractorTest(unittest.TestCase):
    def test_safe_and_unsafe_k8s_fixtures(self):
        safe_out = ce.extract_k8s((FIXTURES_DIR / "k8s_deploy_safe.yml").read_text(encoding="utf-8"))
        unsafe_out = ce.extract_k8s((FIXTURES_DIR / "k8s_deploy_unsafe.yml").read_text(encoding="utf-8"))

        self.assertIn("assume not has_loadbalancer", safe_out)
        self.assertIn("assume not has_nodeport", safe_out)
        self.assertIn("assume not has_public_ingress", safe_out)
        self.assertIn("assume not has_broad_public_ingress", safe_out)
        self.assertIn("assume has_network_policy", safe_out)
        self.assertIn("assume default_deny_ingress", safe_out)
        self.assertIn("assume has_pdb", safe_out)
        self.assertIn("assume cfg_web_api_replicas == 3", safe_out)
        self.assertIn("assume cfg_web_api_max_unavailable == 1", safe_out)
        self.assertIn("assume cfg_web_api_has_pdb", safe_out)
        self.assertIn("assume cfg_web_api_pdb_min_available == 2", safe_out)
        self.assertEqual(safe_out, (REPO / "examples/infra/k8s_safe_extracted.dsl").read_text(encoding="utf-8"))

        self.assertIn("assume has_loadbalancer", unsafe_out)
        self.assertIn("assume has_public_ingress", unsafe_out)
        self.assertIn("assume has_broad_public_ingress", unsafe_out)
        self.assertIn("assume not has_network_policy", unsafe_out)
        self.assertIn("assume not default_deny_ingress", unsafe_out)
        self.assertIn("assume not has_pdb", unsafe_out)
        self.assertIn("assume cfg_web_api_replicas == 1", unsafe_out)
        self.assertEqual(unsafe_out, (REPO / "examples/infra/k8s_unsafe_extracted.dsl").read_text(encoding="utf-8"))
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

    def test_k8s_netpol_ipblock_aggregation_except_and_selectors(self):
        # 1. Cross-rule and cross-policy ipBlock aggregation covering 0.0.0.0/0 & ::/0
        split_cross_policy = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web
              namespace: prod
            spec:
              replicas: 2
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: deny-all
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress: []
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: allow-half-1
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - ipBlock:
                        cidr: 0.0.0.0/1
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: allow-half-2
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - ipBlock:
                        cidr: 128.0.0.0/1
            """
        )
        out_v4 = ce.extract_k8s(split_cross_policy)
        self.assertIn("assume has_public_ingress", out_v4)
        self.assertIn("assume not default_deny_ingress", out_v4)
        self.assertIn("assume has_network_policy", out_v4)

        # Split IPv6 across two rules
        split_v6 = textwrap.dedent(
            """\
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: allow-v6
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - ipBlock:
                        cidr: "::/1"
                - from:
                    - ipBlock:
                        cidr: "8000::/1"
            """
        )
        out_v6 = ce.extract_k8s(split_v6)
        self.assertIn("assume has_public_ingress", out_v6)
        self.assertIn("assume not default_deny_ingress", out_v6)

        # `except` subtracts from 0.0.0.0/0 so alone it does not cover all IPv4
        except_only = textwrap.dedent(
            """\
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: deny-all
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress: []
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: allow-except
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - ipBlock:
                        cidr: 0.0.0.0/0
                        except:
                          - 10.0.0.0/8
            """
        )
        out_exc = ce.extract_k8s(except_only)
        self.assertIn("assume not has_public_ingress", out_exc)
        self.assertIn("assume has_broad_public_ingress", out_exc)
        self.assertIn("assume default_deny_ingress", out_exc)

        # Another policy in same namespace fills the `except` gap -> covers 0.0.0.0/0!
        except_plus_fill = except_only + textwrap.dedent(
            """\
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: fill-gap
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - ipBlock:
                        cidr: 10.0.0.0/8
            """
        )
        out_filled = ce.extract_k8s(except_plus_fill)
        self.assertIn("assume has_public_ingress", out_filled)
        self.assertIn("assume not default_deny_ingress", out_filled)

        # 2. `namespaceSelector: {}` alone and `podSelector: {}` alone clear default_deny_ingress,
        # while combined `{namespaceSelector: {}, podSelector: {matchLabels: ...}}` remains restricted.
        for label, from_item, expect_deny in (
            ("empty namespaceSelector", {"namespaceSelector": {}}, False),
            ("empty podSelector", {"podSelector": {}}, False),
            ("both empty", {"namespaceSelector": {}, "podSelector": {}}, False),
            (
                "empty ns + restricted pod",
                {"namespaceSelector": {}, "podSelector": {"matchLabels": {"role": "gw"}}},
                True,
            ),
            (
                "restricted ns + empty pod",
                {"namespaceSelector": {"matchLabels": {"env": "prod"}}, "podSelector": {}},
                True,
            ),
        ):
            with self.subTest(label=label):
                k8s_obj = {
                    "apiVersion": "v1",
                    "kind": "List",
                    "items": [
                        {
                            "apiVersion": "apps/v1",
                            "kind": "Deployment",
                            "metadata": {"name": "web", "namespace": "ns1"},
                            "spec": {"replicas": 2},
                        },
                        {
                            "apiVersion": "networking.k8s.io/v1",
                            "kind": "NetworkPolicy",
                            "metadata": {"name": "deny", "namespace": "ns1"},
                            "spec": {"podSelector": {}, "policyTypes": ["Ingress"], "ingress": []},
                        },
                        {
                            "apiVersion": "networking.k8s.io/v1",
                            "kind": "NetworkPolicy",
                            "metadata": {"name": "allow", "namespace": "ns1"},
                            "spec": {
                                "podSelector": {},
                                "policyTypes": ["Ingress"],
                                "ingress": [{"from": [from_item]}],
                            },
                        },
                    ],
                }
                out = ce.extract_k8s(json.dumps(k8s_obj))
                if expect_deny:
                    self.assertIn("assume default_deny_ingress", out)
                else:
                    self.assertIn("assume not default_deny_ingress", out)

        # 3. `has_network_policy` strictly per workload namespace
        partial_ns_netpol = textwrap.dedent(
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
        out_partial = ce.extract_k8s(partial_ns_netpol)
        self.assertIn("assume not has_network_policy", out_partial)
        self.assertIn("assume not default_deny_ingress", out_partial)

        # JSON duplicate keys rejected in K8s
        with self.assertRaises(XiryuError):
            ce.extract_k8s('{"apiVersion": "v1", "kind": "Service", "kind": "Ingress", "metadata": {"name": "s"}}')

    def test_k8s_opt_in_ignore_kinds_and_security_guards(self):
        manifest = textwrap.dedent(
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: prod
            ---
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: app-cfg
              namespace: prod
            data:
              LOG_LEVEL: info
            ---
            apiVersion: rbac.authorization.k8s.io/v1
            kind: Role
            metadata:
              name: web-reader
              namespace: prod
            rules: []
            ---
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web
              namespace: prod
            spec:
              replicas: 2
            """
        )
        # Default remains fail-closed
        with self.assertRaises(XiryuError):
            ce.extract_k8s(manifest)

        out_tuple = ce.extract_k8s(
            manifest,
            ignore_kinds=("Namespace", "ConfigMap", "Role"),
        )
        self.assertIn("# WARNING: ignored unmodeled K8s kinds (opt-in): ConfigMap, Namespace, Role", out_tuple)
        self.assertIn("assume cfg_web_replicas == 2", out_tuple)

        out_auto = ce.extract_config(
            manifest,
            fmt="auto",
            ignore_kinds=["ConfigMap,Namespace", "Role"],
        )
        self.assertEqual(out_auto, out_tuple)

        # Works inside K8s `List`
        list_manifest = json.dumps({
            "apiVersion": "v1",
            "kind": "List",
            "items": [
                {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "cfg"}, "data": {"k": "v"}},
                {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "api"}, "spec": {"replicas": 3}},
            ],
        })
        out_list = ce.extract_k8s(list_manifest, ignore_kinds=("ConfigMap",))
        self.assertIn("# WARNING: ignored unmodeled K8s kinds (opt-in): ConfigMap", out_list)
        self.assertIn("assume cfg_api_replicas == 3", out_list)

        # Fail closed when ALL documents are ignored leaving zero modeled resources
        only_unmodeled = textwrap.dedent(
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: prod
            ---
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: app-cfg
            data:
              a: b
            """
        )
        with self.assertRaisesRegex(XiryuError, "no modeled resources"):
            ce.extract_k8s(only_unmodeled, ignore_kinds=("Namespace", "ConfigMap"))

        # Security guard refuses modeled kinds and `*List` (case-insensitive)
        for forbidden in (
            "Deployment",
            "StatefulSet",
            "Service",
            "Ingress",
            "NetworkPolicy",
            "PodDisruptionBudget",
            "List",
            "DeploymentList",
            "StatefulSetList",
            "ServiceList",
            "IngressList",
            "NetworkPolicyList",
            "PodDisruptionBudgetList",
            "ConfigMapList",
            "ingress",
            "deployment",
        ):
            with self.subTest(forbidden_kind=forbidden):
                with self.assertRaisesRegex(XiryuError, "cannot ignore security-modeled Kubernetes kind"):
                    ce.extract_k8s(manifest, ignore_kinds=(forbidden,))

        # Invalid ignore_kinds inputs and non-k8s formats rejected
        for bad_ignore in (("",), ("ConfigMap,",), (",Namespace",), ("   ",), "ConfigMap"):
            with self.subTest(bad_ignore=bad_ignore):
                with self.assertRaises(XiryuError):
                    ce.extract_k8s(manifest, ignore_kinds=bad_ignore)  # type: ignore[arg-type]

        compose_yaml = "services:\n  web:\n    image: nginx\n"
        with self.assertRaises(XiryuError):
            ce.extract_config(compose_yaml, fmt="compose", ignore_kinds=("ConfigMap",))
        with self.assertRaises(XiryuError):
            ce.extract_config(compose_yaml, fmt="auto", ignore_kinds=("ConfigMap",))

    def test_k8s_safe_ignorable_allowlist_and_stderr_warning(self):
        expected_kind_api_versions = {
            "ConfigMap": "v1",
            "Secret": "v1",
            "Namespace": "v1",
            "ServiceAccount": "v1",
            "ResourceQuota": "v1",
            "LimitRange": "v1",
            "PersistentVolume": "v1",
            "PersistentVolumeClaim": "v1",
            "Role": "rbac.authorization.k8s.io/v1",
            "ClusterRole": "rbac.authorization.k8s.io/v1",
            "RoleBinding": "rbac.authorization.k8s.io/v1",
            "ClusterRoleBinding": "rbac.authorization.k8s.io/v1",
            "PriorityClass": "scheduling.k8s.io/v1",
            "RuntimeClass": "node.k8s.io/v1",
            "Lease": "coordination.k8s.io/v1",
            "StorageClass": "storage.k8s.io/v1",
            "VolumeAttachment": "storage.k8s.io/v1",
            "ServiceMonitor": "monitoring.coreos.com/v1",
            "PodMonitor": "monitoring.coreos.com/v1",
            "PrometheusRule": "monitoring.coreos.com/v1",
        }
        expected_allowlist = set(expected_kind_api_versions)
        self.assertEqual(len(expected_allowlist), 20)
        self.assertEqual(set(ce.SAFE_IGNORABLE_K8S_KINDS), expected_allowlist)
        self.assertTrue(issubclass(ce.ConfigExtractError, XiryuError))

        # Every Kind in SAFE_IGNORABLE_K8S_KINDS is accepted with its standard apiVersion and emits stderr warning
        for safe_kind, valid_api_ver in sorted(expected_kind_api_versions.items()):
            with self.subTest(safe_kind=safe_kind):
                docs = [
                    {"apiVersion": valid_api_ver, "kind": safe_kind, "metadata": {"name": "aux-1"}},
                    {"apiVersion": valid_api_ver, "kind": safe_kind, "metadata": {"name": "aux-2"}},
                    {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web"}, "spec": {"replicas": 2}},
                ]
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    out = ce.extract_k8s(
                        json.dumps({"apiVersion": "v1", "kind": "List", "items": docs}),
                        ignore_kinds=(safe_kind,),
                    )
                self.assertIn(f"# WARNING: ignored unmodeled K8s kinds (opt-in): {safe_kind}", out)
                self.assertEqual(
                    err_buf.getvalue().strip(),
                    f"[extract] WARNING: ignored 2 Kubernetes resource(s) via --ignore-kind ({safe_kind}: 2)",
                )

        # Standard alpha/beta versions under the expected API group remain valid
        for beta_kind, beta_api_ver in (
            ("Role", "rbac.authorization.k8s.io/v1beta1"),
            ("ServiceMonitor", "monitoring.coreos.com/v1alpha1"),
        ):
            with self.subTest(beta_kind=beta_kind, beta_api_ver=beta_api_ver):
                beta_docs = [
                    {"apiVersion": beta_api_ver, "kind": beta_kind, "metadata": {"name": "aux"}},
                    {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web"}, "spec": {"replicas": 2}},
                ]
                with contextlib.redirect_stderr(io.StringIO()):
                    out_beta = ce.extract_k8s(
                        json.dumps({"apiVersion": "v1", "kind": "List", "items": beta_docs}),
                        ignore_kinds=(beta_kind,),
                    )
                self.assertIn(f"# WARNING: ignored unmodeled K8s kinds (opt-in): {beta_kind}", out_beta)

        # No stderr warning when --ignore-kind is passed for a safe kind that does not appear in the manifest
        err_none = io.StringIO()
        with contextlib.redirect_stderr(err_none):
            out_none = ce.extract_k8s(
                json.dumps({"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web"}, "spec": {"replicas": 2}}),
                ignore_kinds=("ConfigMap", "Secret"),
            )
        self.assertEqual(err_none.getvalue(), "")
        self.assertNotIn("# WARNING:", out_none)

        # Workload, exposure/routing, availability/admission/TLS-adjacent, case-mismatched, and arbitrary CRD Kinds are refused
        unsafe_or_unknown_kinds = (
            # Unmodeled workload kinds
            "Pod",
            "DaemonSet",
            "Job",
            "CronJob",
            "ReplicaSet",
            "ReplicationController",
            # Exposure / routing / mesh / endpoint kinds
            "Gateway",
            "HTTPRoute",
            "GRPCRoute",
            "TCPRoute",
            "TLSRoute",
            "UDPRoute",
            "VirtualService",
            "DestinationRule",
            "IngressRoute",
            "Endpoints",
            "EndpointSlice",
            # Availability / scaling / admission / TLS / cluster-policy kinds (removed in Major 3 polish)
            "HorizontalPodAutoscaler",
            "VerticalPodAutoscaler",
            "Issuer",
            "ClusterIssuer",
            "Certificate",
            "ValidatingWebhookConfiguration",
            "MutatingWebhookConfiguration",
            "CustomResourceDefinition",
            "PodSecurityPolicy",
            # Case-mismatched & arbitrary CRDs
            "configmap",
            "secret",
            "KafkaCluster",
            "ArgoApplication",
        )
        base_deploy = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\nspec:\n  replicas: 2\n"
        for bad_kind in unsafe_or_unknown_kinds:
            with self.subTest(refused_kind=bad_kind):
                with self.assertRaises(ce.ConfigExtractError):
                    ce.extract_k8s(base_deploy, ignore_kinds=(bad_kind,))

        # Spoofed, wrong-group, missing, or malformed apiVersion on an allowlisted Kind is rejected (ConfigExtractError)
        spoofed_cases = (
            ("crd_spoofing_configmap", {"apiVersion": "evil.io/v1", "kind": "ConfigMap", "metadata": {"name": "fake"}}, "ConfigMap"),
            ("core_v2_configmap", {"apiVersion": "v2", "kind": "ConfigMap", "metadata": {"name": "fake"}}, "ConfigMap"),
            ("missing_apiversion_configmap", {"kind": "ConfigMap", "metadata": {"name": "fake"}}, "ConfigMap"),
            ("empty_apiversion_secret", {"apiVersion": "   ", "kind": "Secret", "metadata": {"name": "fake"}}, "Secret"),
            ("core_group_on_role", {"apiVersion": "v1", "kind": "Role", "metadata": {"name": "fake"}}, "Role"),
            ("evil_group_on_role", {"apiVersion": "evil.io/v1", "kind": "Role", "metadata": {"name": "fake"}}, "Role"),
            ("malformed_ver_on_role", {"apiVersion": "rbac.authorization.k8s.io/notaversion", "kind": "Role", "metadata": {"name": "fake"}}, "Role"),
            ("extra_slash_on_role", {"apiVersion": "rbac.authorization.k8s.io/v1/extra", "kind": "Role", "metadata": {"name": "fake"}}, "Role"),
            ("evil_group_on_servicemonitor", {"apiVersion": "evil.io/v1", "kind": "ServiceMonitor", "metadata": {"name": "fake"}}, "ServiceMonitor"),
            ("core_group_on_storageclass", {"apiVersion": "v1", "kind": "StorageClass", "metadata": {"name": "fake"}}, "StorageClass"),
        )
        for label, bad_doc, ign_kind in spoofed_cases:
            with self.subTest(spoofed_api_version=label):
                payload = json.dumps({
                    "apiVersion": "v1",
                    "kind": "List",
                    "items": [
                        bad_doc,
                        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web"}, "spec": {"replicas": 2}},
                    ],
                })
                with self.assertRaises(ce.ConfigExtractError):
                    ce.extract_k8s(payload, ignore_kinds=(ign_kind,))

        # Adversarial reproducer (Gateway + HTTPRoute + hostNetwork Pod alongside safe Deployment/NetPol/PDB)
        gw_pod_manifest = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web-api
              labels:
                app: web-api
            spec:
              replicas: 3
              selector:
                matchLabels:
                  app: web-api
              template:
                metadata:
                  labels:
                    app: web-api
                spec:
                  containers:
                    - name: web-api
                      image: ghcr.io/example/web-api:1.4.2
            ---
            apiVersion: gateway.networking.k8s.io/v1
            kind: Gateway
            metadata:
              name: public-gw
            spec:
              gatewayClassName: external-lb
            ---
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata:
              name: expose-db
            spec:
              parentRefs:
                - name: public-gw
            ---
            apiVersion: v1
            kind: Pod
            metadata:
              name: debug
            spec:
              hostNetwork: true
              containers:
                - name: sh
                  image: busybox
            """
        )
        with tempfile.TemporaryDirectory() as td:
            gw_file = Path(td) / "k8s_gw.yml"
            gw_file.write_text(gw_pod_manifest, encoding="utf-8")
            for attempt in (
                ["domain", "extract", "k8s", str(gw_file), "--ignore-kind", "Gateway,HTTPRoute,Pod"],
                ["domain", "extract", "k8s", str(gw_file), "--ignore-kind", "Pod"],
                ["domain", "extract", "k8s", str(gw_file), "--ignore-kind", "Gateway"],
                ["domain", "extract", "k8s", str(gw_file), "--ignore-kind", "HTTPRoute"],
            ):
                proc = run_xiryu(*attempt)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("[xiryu] ERROR:", proc.stderr)

            cm_manifest = Path(td) / "k8s_cm.yml"
            cm_manifest.write_text(
                base_deploy
                + "---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c1\n"
                + "---\napiVersion: v1\nkind: Secret\nmetadata:\n  name: s1\n"
                + "---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c2\n",
                encoding="utf-8",
            )
            proc_ok = run_xiryu("domain", "extract", "k8s", str(cm_manifest), "--ignore-kind", "ConfigMap,Secret")
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            self.assertIn(
                "[extract] WARNING: ignored 3 Kubernetes resource(s) via --ignore-kind (ConfigMap: 2, Secret: 1)",
                proc_ok.stderr,
            )
            self.assertIn("# WARNING: ignored unmodeled K8s kinds (opt-in): ConfigMap, Secret", proc_ok.stdout)

            spoof_cm = Path(td) / "k8s_spoof_cm.yml"
            spoof_cm.write_text(
                base_deploy + "---\napiVersion: evil.io/v1\nkind: ConfigMap\nmetadata:\n  name: fake\n",
                encoding="utf-8",
            )
            for bad_cli in (
                ["domain", "extract", "k8s", str(cm_manifest), "--ignore-kind", "HorizontalPodAutoscaler"],
                ["domain", "extract", "k8s", str(cm_manifest), "--ignore-kind", "Issuer"],
                ["domain", "extract", "k8s", str(spoof_cm), "--ignore-kind", "ConfigMap"],
            ):
                proc_bad = run_xiryu(*bad_cli)
                self.assertEqual(proc_bad.returncode, 2, proc_bad.stdout + proc_bad.stderr)
                self.assertIn("[xiryu] ERROR:", proc_bad.stderr)

    def test_k8s_netpol_invalid_cidr_fails_closed(self):
        bad_cidr_np = textwrap.dedent(
            """\
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: bad-cidr
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - ipBlock:
                        cidr: not-a-cidr
            """
        )
        with self.assertRaisesRegex(XiryuError, "invalid Kubernetes NetworkPolicy ipBlock.cidr"):
            ce.extract_k8s(bad_cidr_np)

        bad_except_np = textwrap.dedent(
            """\
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: bad-except
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - ipBlock:
                        cidr: 0.0.0.0/0
                        except:
                          - 999.999.999.999/0
            """
        )
        with self.assertRaisesRegex(XiryuError, "invalid Kubernetes NetworkPolicy ipBlock.except CIDR"):
            ce.extract_k8s(bad_except_np)

    def test_k8s_pdb_percentages_across_all_matching_workloads(self):
        # Regardless of workload order, shared PDB minAvailable="50%" across replicas 4 & 2 -> min(2, 1) = 1
        for first_rep, second_rep in ((4, 2), (2, 4)):
            with self.subTest(order=(first_rep, second_rep)):
                docs = [
                    {
                        "apiVersion": "apps/v1",
                        "kind": "Deployment",
                        "metadata": {"name": "a-svc", "namespace": "prod"},
                        "spec": {"replicas": first_rep, "template": {"metadata": {"labels": {"tier": "app"}}}},
                    },
                    {
                        "apiVersion": "apps/v1",
                        "kind": "Deployment",
                        "metadata": {"name": "b-svc", "namespace": "prod"},
                        "spec": {"replicas": second_rep, "template": {"metadata": {"labels": {"tier": "app"}}}},
                    },
                    {
                        "apiVersion": "policy/v1",
                        "kind": "PodDisruptionBudget",
                        "metadata": {"name": "shared-pdb", "namespace": "prod"},
                        "spec": {"minAvailable": "50%", "selector": {"matchLabels": {"tier": "app"}}},
                    },
                ]
                out = ce.extract_k8s(json.dumps({"apiVersion": "v1", "kind": "List", "items": docs}))
                self.assertIn("assume cfg_shared_pdb_min_available == 1", out)
                self.assertIn("assume cfg_a_svc_has_pdb", out)
                self.assertIn("assume cfg_b_svc_has_pdb", out)

        # Shared PDB maxUnavailable="50%" across replicas 4 & 1 -> effective for 4, NOT effective for 1
        docs_mu = [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "big", "namespace": "prod"},
                "spec": {"replicas": 4, "template": {"metadata": {"labels": {"tier": "app"}}}},
            },
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "tiny", "namespace": "prod"},
                "spec": {"replicas": 1, "template": {"metadata": {"labels": {"tier": "app"}}}},
            },
            {
                "apiVersion": "policy/v1",
                "kind": "PodDisruptionBudget",
                "metadata": {"name": "shared-mu", "namespace": "prod"},
                "spec": {"maxUnavailable": "50%", "selector": {"matchLabels": {"tier": "app"}}},
            },
        ]
        out_mu = ce.extract_k8s(json.dumps({"apiVersion": "v1", "kind": "List", "items": docs_mu}))
        self.assertIn("assume cfg_big_has_pdb", out_mu)
        self.assertIn("assume not cfg_tiny_has_pdb", out_mu)


class TerraformExtractorTest(unittest.TestCase):
    def test_split_sg_demo_fixture_union_is_public(self):
        """README 60-second demo (Issue #27): two SGs on one DB, 0.0.0.0/1 and 128.0.0.0/1."""
        raw = (FIXTURES_DIR / "tf_plan_split_sg.json").read_text(encoding="utf-8")
        out = ce.extract_terraform(raw)
        self.assertEqual(
            ce.extract_config(raw, fmt="terraform", filename="tf_plan_split_sg.json"),
            (REPO / "examples/infra/tf_split_sg_extracted.dsl").read_text(encoding="utf-8"),
        )
        for line in ("assume public_db_exposed", "assume not publicly_accessible", "assume not has_unencrypted_storage"):
            self.assertIn(line + "\n", out)
        # Each group alone opens half of IPv4: broad, but not the whole space.
        for keep in ("sg-office-vpn", "sg-partner-api"):
            with self.subTest(only=keep):
                plan = json.loads(raw)
                plan["planned_values"]["root_module"]["resources"][0]["values"]["vpc_security_group_ids"] = [keep]
                one = ce.extract_terraform(json.dumps(plan))
                self.assertIn("assume not public_db_exposed\n", one)
                self.assertIn("assume broad_public_db_exposed\n", one)

    def test_safe_and_unsafe_terraform_fixtures(self):
        safe_out = ce.extract_terraform((FIXTURES_DIR / "tf_plan_safe.json").read_text(encoding="utf-8"))
        unsafe_out = ce.extract_terraform((FIXTURES_DIR / "tf_plan_unsafe.json").read_text(encoding="utf-8"))

        self.assertIn("assume not has_public_ingress", safe_out)
        self.assertIn("assume not has_broad_public_ingress", safe_out)
        self.assertIn("assume not public_db_exposed", safe_out)
        self.assertIn("assume not broad_public_db_exposed", safe_out)
        self.assertIn("assume not external_db_exposed", safe_out)
        self.assertIn("assume not has_unencrypted_storage", safe_out)
        self.assertIn("assume not publicly_accessible", safe_out)
        self.assertIn("assume cfg_app_count == 2", safe_out)
        self.assertIn("assume cfg_primary_count == 1", safe_out)

        self.assertIn("assume has_public_ingress", unsafe_out)
        self.assertIn("assume has_broad_public_ingress", unsafe_out)
        self.assertIn("assume public_db_exposed", unsafe_out)
        self.assertIn("assume broad_public_db_exposed", unsafe_out)
        self.assertIn("assume external_db_exposed", unsafe_out)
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
                                    "values": {
                                        "security_group_id": "sg-edge",
                                        "cidr_ipv6": "::/0",
                                        "from_port": 443,
                                        "to_port": 443,
                                    },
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
                            "values": {
                                "security_group_id": "sg-1",
                                "cidr_ipv6": "0::0/0",
                                "ip_protocol": "-1",
                            },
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

    def test_terraform_newly_created_sg_split_rules_ports_allowlist_and_gcp_sql(self):
        # 1. Newly created SG (id unknown at plan time) combining inline + standalone rule via configuration
        new_sg_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.db_sg",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "db_sg",
                            "values": {
                                "ingress": [
                                    {
                                        "from_port": 443,
                                        "to_port": 443,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["0.0.0.0/1"],
                                    }
                                ]
                            },
                        },
                        {
                            "address": "aws_security_group_rule.half2",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "half2",
                            "values": {
                                "type": "ingress",
                                "from_port": 443,
                                "to_port": 443,
                                "protocol": "tcp",
                                "cidr_blocks": ["128.0.0.0/1"],
                            },
                        },
                        {
                            "address": "aws_db_instance.primary",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "primary",
                            "values": {"publicly_accessible": False, "storage_encrypted": True},
                        },
                    ]
                }
            },
            "resource_changes": [
                {
                    "address": "aws_security_group.db_sg",
                    "mode": "managed",
                    "type": "aws_security_group",
                    "name": "db_sg",
                    "change": {"actions": ["create"], "after_unknown": {"id": True, "arn": True}},
                },
                {
                    "address": "aws_security_group_rule.half2",
                    "mode": "managed",
                    "type": "aws_security_group_rule",
                    "name": "half2",
                    "change": {"actions": ["create"], "after_unknown": {"id": True, "security_group_id": True}},
                },
            ],
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group_rule.half2",
                            "expressions": {
                                "security_group_id": {"references": ["aws_security_group.db_sg.id"]}
                            },
                        },
                        {
                            "address": "aws_db_instance.primary",
                            "expressions": {
                                "vpc_security_group_ids": {"references": ["aws_security_group.db_sg.id"]}
                            },
                        },
                    ]
                }
            },
        }
        out_new_sg = ce.extract_terraform(json.dumps(new_sg_plan))
        self.assertIn("assume has_public_ingress", out_new_sg)
        self.assertIn("assume public_db_exposed", out_new_sg)

        # Split rules in `change.after` collapsed
        after_split_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.web",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "web",
                            "values": {},
                        }
                    ]
                }
            },
            "resource_changes": [
                {
                    "address": "aws_security_group.web",
                    "mode": "managed",
                    "type": "aws_security_group",
                    "name": "web",
                    "change": {
                        "actions": ["create"],
                        "after": {
                            "ingress": [
                                {"from_port": 5432, "to_port": 5432, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/1"]},
                                {"from_port": 5432, "to_port": 5432, "protocol": "tcp", "cidr_blocks": ["128.0.0.0/1"]},
                            ]
                        },
                        "after_unknown": {"id": True},
                    },
                }
            ],
        }
        out_after_split = ce.extract_terraform(json.dumps(after_split_plan))
        self.assertIn("assume has_public_ingress", out_after_split)
        self.assertIn("assume public_db_exposed", out_after_split)

        # 2. `ip_protocol: "all"`, Azure `"Any"` protocol/port, and unknown/missing/wildcard ports
        all_proto_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_vpc_security_group_ingress_rule.all_str",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "all_str",
                            "values": {
                                "security_group_id": "sg-all",
                                "cidr_ipv4": "0.0.0.0/0",
                                "ip_protocol": "all",
                            },
                        }
                    ]
                }
            }
        }
        out_all_str = ce.extract_terraform(json.dumps(all_proto_plan))
        self.assertIn("assume has_public_ingress", out_all_str)
        self.assertIn("assume public_db_exposed", out_all_str)

        missing_ports_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.wildcard",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "wildcard",
                            "values": {"ingress": [{"protocol": "tcp", "cidr_blocks": ["0.0.0.0/0"]}]},
                        }
                    ]
                }
            }
        }
        out_missing_ports = ce.extract_terraform(json.dumps(missing_ports_plan))
        self.assertIn("assume has_public_ingress", out_missing_ports)
        self.assertIn("assume public_db_exposed", out_missing_ports)

        for az_rule in (
            {"direction": "Inbound", "access": "Allow", "source_address_prefix": "*", "protocol": "Any", "destination_port_range": "443"},
            {"direction": "Inbound", "access": "Allow", "source_address_prefix": "*", "protocol": "Tcp", "destination_port_range": "Any"},
            {"direction": "Inbound", "access": "Allow", "source_address_prefix": "*", "protocol": "Tcp"},
        ):
            with self.subTest(azure_rule=az_rule):
                az_plan = {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "azurerm_network_security_group.nsg",
                                    "mode": "managed",
                                    "type": "azurerm_network_security_group",
                                    "name": "nsg",
                                    "values": {"security_rule": [az_rule]},
                                }
                            ]
                        }
                    }
                }
                out_az = ce.extract_terraform(json.dumps(az_plan))
                self.assertIn("assume has_public_ingress", out_az)
                self.assertIn("assume public_db_exposed", out_az)

        # 3. Benign-only `after_unknown` allowlist rejects non-benign attrs (incl. vpc_security_group_ids, security_groups, ports)
        for bad_unknown in (
            {"vpc_security_group_ids": [True]},
            {"security_groups": [True]},
            {"security_group_id": True},
            {"ip_configuration": [{"ipv4_enabled": True}]},
            {"settings": [{"ip_configuration": [{"ipv4_enabled": True}]}]},
            {"from_port": True},
            {"to_port": True},
            True,
        ):
            with self.subTest(bad_after_unknown=bad_unknown):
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
                            "change": {"actions": ["create"], "after_unknown": bad_unknown},
                        }
                    ],
                }
                with self.assertRaises(XiryuError):
                    ce.extract_terraform(json.dumps(plan))

        benign_unknown_plan = {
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
                            "uid": True,
                            "self_link": True,
                            "etag": True,
                            "tags_all": {"Env": True},
                            "owner_id": True,
                            "creation_date": True,
                            "create_time": True,
                            "update_time": True,
                            "last_modified": True,
                            "endpoint": True,
                            "address": True,
                            "hosted_zone_id": True,
                            "resource_id": True,
                            "status": True,
                            "state": True,
                        },
                    },
                }
            ],
        }
        out_benign = ce.extract_terraform(json.dumps(benign_unknown_plan))
        self.assertIn("assume not publicly_accessible", out_benign)

        # 4. GCP Cloud SQL `settings[*].ip_configuration[*].ipv4_enabled` & `authorized_networks[*].value`
        gcp_sql_ipv4 = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_sql_database_instance.db",
                            "mode": "managed",
                            "type": "google_sql_database_instance",
                            "name": "db",
                            "values": {
                                "settings": [{"ip_configuration": [{"ipv4_enabled": True}]}]
                            },
                        }
                    ]
                }
            }
        }
        out_gcp_v4 = ce.extract_terraform(json.dumps(gcp_sql_ipv4))
        self.assertIn("assume public_db_exposed", out_gcp_v4)
        self.assertIn("assume has_public_ingress", out_gcp_v4)
        self.assertIn("assume publicly_accessible", out_gcp_v4)

        gcp_sql_auth_nets = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_sql_database_instance.db",
                            "mode": "managed",
                            "type": "google_sql_database_instance",
                            "name": "db",
                            "values": {
                                "settings": [
                                    {
                                        "ip_configuration": [
                                            {
                                                "ipv4_enabled": False,
                                                "authorized_networks": [
                                                    {"name": "h1", "value": "0.0.0.0/1"},
                                                    {"name": "h2", "value": "128.0.0.0/1"},
                                                ],
                                            }
                                        ]
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        }
        out_gcp_auth = ce.extract_terraform(json.dumps(gcp_sql_auth_nets))
        self.assertIn("assume public_db_exposed", out_gcp_auth)
        self.assertIn("assume has_public_ingress", out_gcp_auth)

        gcp_sql_private = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_sql_database_instance.db",
                            "mode": "managed",
                            "type": "google_sql_database_instance",
                            "name": "db",
                            "values": {
                                "settings": [
                                    {
                                        "ip_configuration": [
                                            {
                                                "ipv4_enabled": False,
                                                "authorized_networks": [{"name": "corp", "value": "10.20.0.0/16"}],
                                            }
                                        ]
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        }
        out_gcp_priv = ce.extract_terraform(json.dumps(gcp_sql_private))
        self.assertIn("assume not public_db_exposed", out_gcp_priv)
        self.assertIn("assume not has_public_ingress", out_gcp_priv)
        self.assertIn("assume not publicly_accessible", out_gcp_priv)

        # Duplicate keys in Terraform JSON rejected
        dup_tf = '{"planned_values": {"root_module": {"resources": []}}, "planned_values": {}}'
        with self.assertRaises(XiryuError):
            ce.extract_terraform(dup_tf)

    def test_azure_nsg_any_prefix_and_invalid_cidrs_fail_closed(self):
        # Azure NSG `source_address_prefix: "Any"` / `"any"` & `source_address_prefixes: ["10.0.0.0/8", "Any"]`
        for label, rule_fields, expect_db in (
            (
                "nsg_any_db",
                {"source_address_prefix": "Any", "destination_port_range": "5432"},
                True,
            ),
            (
                "nsg_any_lower_web",
                {"source_address_prefix": "any", "destination_port_range": "443"},
                False,
            ),
            (
                "nsg_prefixes_any",
                {"source_address_prefixes": ["10.0.0.0/8", "Any"], "destination_port_range": "3306"},
                True,
            ),
        ):
            with self.subTest(azure_case=label):
                plan = {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "azurerm_network_security_rule.allow_in",
                                    "mode": "managed",
                                    "type": "azurerm_network_security_rule",
                                    "name": "allow_in",
                                    "values": {
                                        "resource_group_name": "rg-prod",
                                        "network_security_group_name": "nsg-prod",
                                        "direction": "Inbound",
                                        "access": "Allow",
                                        "protocol": "Tcp",
                                        **rule_fields,
                                    },
                                }
                            ]
                        }
                    }
                }
                out = ce.extract_terraform(json.dumps(plan))
                self.assertIn("assume has_public_ingress", out)
                if expect_db:
                    self.assertIn("assume public_db_exposed", out)
                else:
                    self.assertIn("assume not public_db_exposed", out)

        # Safe Azure internal service tags remain non-public
        for tag in ("VirtualNetwork", "AzureLoadBalancer"):
            with self.subTest(internal_tag=tag):
                plan = {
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
                                                "source_address_prefix": tag,
                                                "destination_port_range": "443",
                                            }
                                        ]
                                    },
                                }
                            ]
                        }
                    }
                }
                out = ce.extract_terraform(json.dumps(plan))
                self.assertIn("assume not has_public_ingress", out)

        # Invalid CIDR strings must fail closed with XiryuError across extractors
        self.assertFalse(ce._cidr_list_is_public(["10.0.0.0/8"]))
        with self.assertRaises(XiryuError):
            ce._cidr_list_is_public(["not-a-cidr"])

        invalid_cidr_plans = [
            (
                "aws_sg",
                {
                    "address": "aws_security_group.bad",
                    "mode": "managed",
                    "type": "aws_security_group",
                    "name": "bad",
                    "values": {"ingress": [{"from_port": 443, "to_port": 443, "protocol": "tcp", "cidr_blocks": ["not-a-cidr"]}]},
                },
            ),
            (
                "aws_vpc_rule",
                {
                    "address": "aws_vpc_security_group_ingress_rule.bad",
                    "mode": "managed",
                    "type": "aws_vpc_security_group_ingress_rule",
                    "name": "bad",
                    "values": {"cidr_ipv4": "999.0.0.1/0", "from_port": 443, "to_port": 443},
                },
            ),
            (
                "gcp_fw",
                {
                    "address": "google_compute_firewall.bad",
                    "mode": "managed",
                    "type": "google_compute_firewall",
                    "name": "bad",
                    "values": {"direction": "INGRESS", "source_ranges": ["10.0.0.0/33"], "allow": [{"IPProtocol": "tcp", "ports": ["443"]}]},
                },
            ),
            (
                "gcp_sql_auth",
                {
                    "address": "google_sql_database_instance.bad",
                    "mode": "managed",
                    "type": "google_sql_database_instance",
                    "name": "bad",
                    "values": {"settings": [{"ip_configuration": [{"ipv4_enabled": False, "authorized_networks": [{"name": "x", "value": "bad-cidr"}]}]}]},
                },
            ),
            (
                "azure_nsg_bad_cidr",
                {
                    "address": "azurerm_network_security_group.bad",
                    "mode": "managed",
                    "type": "azurerm_network_security_group",
                    "name": "bad",
                    "values": {"security_rule": [{"direction": "Inbound", "access": "Allow", "source_address_prefix": "10.0.0.0/99"}]},
                },
            ),
            (
                "azure_nsg_mixed_any_and_bad",
                {
                    "address": "azurerm_network_security_rule.bad",
                    "mode": "managed",
                    "type": "azurerm_network_security_rule",
                    "name": "bad",
                    "values": {"direction": "Inbound", "access": "Allow", "source_address_prefixes": ["Any", "not-a-cidr"]},
                },
            ),
        ]
        for label, resource in invalid_cidr_plans:
            with self.subTest(invalid_cidr=label):
                plan = {"planned_values": {"root_module": {"resources": [resource]}}}
                with self.assertRaises(ce.ConfigExtractError):
                    ce.extract_terraform(json.dumps(plan))

        # Empty/non-string CIDRs in _cidr_list_is_public and CIDR fields never silently continue-skip
        for bad_cidr_list in ([""], ["   "], [123], "0.0.0.0/0", ["10.0.0.0/8", ""]):
            with self.subTest(bad_cidr_list=bad_cidr_list):
                with self.assertRaises(ce.ConfigExtractError):
                    ce._cidr_list_is_public(bad_cidr_list)

        # Azure NSG Inbound Allow rules with missing/empty/ASG-only sources or invalid direction/access fail closed
        for label, bad_az_rule in (
            ("omitted_sources", {"direction": "Inbound", "access": "Allow", "protocol": "Tcp", "destination_port_range": "5432"}),
            ("empty_prefix_and_prefixes", {"direction": "Inbound", "access": "Allow", "source_address_prefix": "", "source_address_prefixes": []}),
            ("whitespace_prefix", {"direction": "Inbound", "access": "Allow", "source_address_prefix": "   "}),
            ("empty_entry_in_prefixes", {"direction": "Inbound", "access": "Allow", "source_address_prefixes": ["10.0.0.0/8", ""]}),
            (
                "asg_only_inbound_allow",
                {
                    "direction": "Inbound",
                    "access": "Allow",
                    "source_application_security_group_ids": ["/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Network/applicationSecurityGroups/web"],
                    "destination_port_range": "5432",
                },
            ),
            ("missing_direction", {"access": "Allow", "source_address_prefix": "*"}),
            ("missing_access", {"direction": "Inbound", "source_address_prefix": "*"}),
        ):
            for rtype in ("azurerm_network_security_group", "azurerm_network_security_rule"):
                with self.subTest(azure_fail_closed=label, rtype=rtype):
                    res_obj = (
                        {
                            "address": "azurerm_network_security_group.nsg",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "nsg",
                            "values": {"security_rule": [bad_az_rule]},
                        }
                        if rtype == "azurerm_network_security_group"
                        else {
                            "address": "azurerm_network_security_rule.r",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r",
                            "values": bad_az_rule,
                        }
                    )
                    plan = {"planned_values": {"root_module": {"resources": [res_obj]}}}
                    with self.assertRaises(ce.ConfigExtractError):
                        ce.extract_terraform(json.dumps(plan))

        # Split CIDR across inline Azure NSG + standalone azurerm_network_security_rule on the same NSG name
        az_split_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_group.db_nsg",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "db_nsg",
                            "values": {
                                "name": "prod-db-nsg",
                                "resource_group_name": "prod-rg",
                                "security_rule": [
                                    {
                                        "direction": "Inbound",
                                        "access": "Allow",
                                        "source_address_prefix": "0.0.0.0/1",
                                        "destination_port_range": "5432",
                                    }
                                ],
                            },
                        },
                        {
                            "address": "azurerm_network_security_rule.half2",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "half2",
                            "values": {
                                "resource_group_name": "prod-rg",
                                "network_security_group_name": "prod-db-nsg",
                                "direction": "Inbound",
                                "access": "Allow",
                                "source_address_prefix": "",
                                "source_address_prefixes": ["128.0.0.0/1"],
                                "destination_port_range": "5432",
                            },
                        },
                    ]
                }
            }
        }
        out_az_split = ce.extract_terraform(json.dumps(az_split_plan))
        self.assertIn("assume has_public_ingress", out_az_split)
        self.assertIn("assume public_db_exposed", out_az_split)

    def test_graduated_broad_public_and_external_cidr_exposure(self):
        # 1. Exact external routable address-space counting & CIDR predicates
        private_cidrs = [
            "0.0.0.0/8",
            "10.0.0.0/8",
            "100.64.0.0/10",
            "127.0.0.0/8",
            "169.254.0.0/16",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "224.0.0.0/4",
            "240.0.0.0/4",
            "::/128",
            "::1/128",
            "fc00::/7",
            "fe80::/10",
            "ff00::/8",
        ]
        for c in private_cidrs:
            with self.subTest(internal_cidr=c):
                self.assertFalse(ce._cidr_list_is_public([c]))
                self.assertFalse(ce._cidr_list_is_broad_public([c]))
                self.assertFalse(ce._cidr_list_is_external([c]))
        self.assertFalse(ce._cidr_list_is_broad_public(private_cidrs))
        self.assertFalse(ce._cidr_list_is_external(private_cidrs))
        self.assertFalse(ce._cidr_list_is_external(["VirtualNetwork", "AzureLoadBalancer"]))

        # Narrow external CIDRs (including TEST-NET documentation blocks like 203.0.113.10/32)
        for narrow in (
            ["203.0.113.10/32"],
            ["203.0.113.0/24"],
            ["192.0.2.5/32"],
            ["198.51.100.42/32"],
            ["8.8.8.8/32"],
            ["1.0.0.0/9"],  # 2^23 external IPv4 < 2^24
            ["2001:db8::1/128"],
            ["2001:db8::/33"],  # 2^95 external IPv6 < 2^96
            ["10.0.0.0/8", "203.0.113.10/32"],
        ):
            with self.subTest(narrow_external=narrow):
                self.assertFalse(ce._cidr_list_is_public(narrow))
                self.assertFalse(ce._cidr_list_is_broad_public(narrow))
                self.assertTrue(ce._cidr_list_is_external(narrow))

        v4_203, v6_203 = ce._count_external_addresses([ce._parse_cidr("203.0.113.10/32")], [])  # type: ignore[list-item]
        self.assertEqual((v4_203, v6_203), (1, 0))

        # Broad-public (non-full) CIDRs & unions
        for broad_non_full in (
            ["0.0.0.0/1"],
            ["128.0.0.0/1"],
            ["0.0.0.0/7"],  # 0.0.0.0/8 excluded -> exactly 2^24 external IPv4 in 1.0.0.0/8
            ["1.0.0.0/8"],
            ["1.0.0.0/9", "1.128.0.0/9"],
            ["0.0.0.0/2", "64.0.0.0/2", "128.0.0.0/2", "192.0.0.0/3", "224.0.0.0/4"],
            ["::/1"],
            ["2000::/3"],
            ["2001:db8::/32"],
        ):
            with self.subTest(broad_non_full=broad_non_full):
                self.assertFalse(ce._cidr_list_is_public(broad_non_full))
                self.assertTrue(ce._cidr_list_is_broad_public(broad_non_full))
                self.assertTrue(ce._cidr_list_is_external(broad_non_full))

        # Wildcards & full-public
        for full_src in (["*"], ["Internet"], ["Any"], ["0.0.0.0/0"], ["::/0"]):
            with self.subTest(full_src=full_src):
                self.assertTrue(ce._cidr_list_is_broad_public(full_src))
                self.assertTrue(ce._cidr_list_is_external(full_src))
        with self.assertRaises(ce.ConfigExtractError):
            ce._cidr_list_is_broad_public(["*"], allow_wildcards=False)
        with self.assertRaises(ce.ConfigExtractError):
            ce._cidr_list_is_broad_public(["Any", "not-a-cidr"])
        with self.assertRaises(ce.ConfigExtractError):
            ce._cidr_list_is_external(["Any", "not-a-cidr"])

        # 2. Kubernetes NetworkPolicy broad vs narrow vs private ipBlocks
        def _k8s_np_with_cidrs(cidrs: list[str]) -> str:
            peers = [{"ipBlock": {"cidr": c}} for c in cidrs]
            doc = {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "NetworkPolicy",
                "metadata": {"name": "np", "namespace": "prod"},
                "spec": {"podSelector": {}, "policyTypes": ["Ingress"], "ingress": [{"from": peers}]},
            }
            return ce.extract_k8s(json.dumps(doc))

        out_k8s_broad_v4 = _k8s_np_with_cidrs(["0.0.0.0/1"])
        self.assertIn("assume not has_public_ingress", out_k8s_broad_v4)
        self.assertIn("assume has_broad_public_ingress", out_k8s_broad_v4)

        out_k8s_broad_v6 = _k8s_np_with_cidrs(["2000::/3"])
        self.assertIn("assume not has_public_ingress", out_k8s_broad_v6)
        self.assertIn("assume has_broad_public_ingress", out_k8s_broad_v6)

        for non_broad_k8s in (["10.0.0.0/8", "100.64.0.0/10", "fc00::/7"], ["203.0.113.0/24"]):
            with self.subTest(k8s_non_broad=non_broad_k8s):
                out_nb = _k8s_np_with_cidrs(non_broad_k8s)
                self.assertIn("assume not has_public_ingress", out_nb)
                self.assertIn("assume not has_broad_public_ingress", out_nb)

        # 3. Terraform AWS SG / GCP Cloud SQL / GCP FW / Azure NSG graduated DB exposure
        def _tf_aws_db_plan(v4_cidrs: list[str], v6_cidrs: list[str] | None = None, port: int = 5432) -> str:
            plan = {
                "planned_values": {
                    "root_module": {
                        "resources": [
                            {
                                "address": "aws_security_group.sg",
                                "mode": "managed",
                                "type": "aws_security_group",
                                "name": "sg",
                                "values": {
                                    "ingress": [
                                        {
                                            "from_port": port,
                                            "to_port": port,
                                            "protocol": "tcp",
                                            "cidr_blocks": v4_cidrs,
                                            "ipv6_cidr_blocks": v6_cidrs or [],
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
            return ce.extract_terraform(json.dumps(plan))

        # 0.0.0.0/1 on DB port 5432 -> broad_public_db_exposed & external_db_exposed True, public_db_exposed False
        out_tf_half = _tf_aws_db_plan(["0.0.0.0/1"])
        self.assertIn("assume not has_public_ingress", out_tf_half)
        self.assertIn("assume has_broad_public_ingress", out_tf_half)
        self.assertIn("assume not public_db_exposed", out_tf_half)
        self.assertIn("assume broad_public_db_exposed", out_tf_half)
        self.assertIn("assume external_db_exposed", out_tf_half)

        # Narrow external IP 203.0.113.10/32 on DB port 5432 -> ONLY external_db_exposed True
        out_tf_narrow = _tf_aws_db_plan(["203.0.113.10/32"])
        self.assertIn("assume not has_public_ingress", out_tf_narrow)
        self.assertIn("assume not has_broad_public_ingress", out_tf_narrow)
        self.assertIn("assume not public_db_exposed", out_tf_narrow)
        self.assertIn("assume not broad_public_db_exposed", out_tf_narrow)
        self.assertIn("assume external_db_exposed", out_tf_narrow)

        # Narrow external IP on NON-DB port 443 -> all DB & public/broad flags False
        out_tf_web_narrow = _tf_aws_db_plan(["203.0.113.10/32"], port=443)
        self.assertIn("assume not has_public_ingress", out_tf_web_narrow)
        self.assertIn("assume not has_broad_public_ingress", out_tf_web_narrow)
        self.assertIn("assume not public_db_exposed", out_tf_web_narrow)
        self.assertIn("assume not broad_public_db_exposed", out_tf_web_narrow)
        self.assertIn("assume not external_db_exposed", out_tf_web_narrow)

        # RFC1918 / CGNAT / loopback / link-local / ULA -> ALL public/broad/external flags False
        out_tf_priv = _tf_aws_db_plan(
            ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16"],
            ["fc00::/7", "fe80::/10"],
        )
        self.assertIn("assume not has_public_ingress", out_tf_priv)
        self.assertIn("assume not has_broad_public_ingress", out_tf_priv)
        self.assertIn("assume not public_db_exposed", out_tf_priv)
        self.assertIn("assume not broad_public_db_exposed", out_tf_priv)
        self.assertIn("assume not external_db_exposed", out_tf_priv)

        # GCP Cloud SQL authorized_networks & Azure NSG graduated exposure
        for gcp_cidr, exp_broad, exp_ext in (
            ("0.0.0.0/1", True, True),
            ("203.0.113.0/24", False, True),
            ("10.0.0.0/8", False, False),
        ):
            with self.subTest(gcp_sql_cidr=gcp_cidr):
                gcp_plan = {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "google_sql_database_instance.db",
                                    "mode": "managed",
                                    "type": "google_sql_database_instance",
                                    "name": "db",
                                    "values": {
                                        "settings": [
                                            {
                                                "ip_configuration": [
                                                    {
                                                        "ipv4_enabled": False,
                                                        "authorized_networks": [{"name": "net", "value": gcp_cidr}],
                                                    }
                                                ]
                                            }
                                        ]
                                    },
                                }
                            ]
                        }
                    }
                }
                out_g = ce.extract_terraform(json.dumps(gcp_plan))
                self.assertIn("assume not public_db_exposed", out_g)
                self.assertIn(
                    "assume broad_public_db_exposed" if exp_broad else "assume not broad_public_db_exposed", out_g
                )
                self.assertIn("assume external_db_exposed" if exp_ext else "assume not external_db_exposed", out_g)

        for az_prefix, exp_broad, exp_ext in (
            ("0.0.0.0/1", True, True),
            ("203.0.113.10/32", False, True),
            ("VirtualNetwork", False, False),
        ):
            with self.subTest(azure_prefix=az_prefix):
                az_p = {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "azurerm_network_security_rule.db",
                                    "mode": "managed",
                                    "type": "azurerm_network_security_rule",
                                    "name": "db",
                                    "values": {
                                        "resource_group_name": "prod-rg",
                                        "network_security_group_name": "db-nsg",
                                        "direction": "Inbound",
                                        "access": "Allow",
                                        "protocol": "Tcp",
                                        "source_address_prefix": az_prefix,
                                        "destination_port_range": "5432",
                                    },
                                }
                            ]
                        }
                    }
                }
                out_az_grad = ce.extract_terraform(json.dumps(az_p))
                self.assertIn("assume not public_db_exposed", out_az_grad)
                self.assertIn(
                    "assume broad_public_db_exposed" if exp_broad else "assume not broad_public_db_exposed",
                    out_az_grad,
                )
                self.assertIn(
                    "assume external_db_exposed" if exp_ext else "assume not external_db_exposed",
                    out_az_grad,
                )

        # Multi-SG attachment union on a single RDS DB (1.0.0.0/9 + 1.128.0.0/9 = 1.0.0.0/8 = 2^24 external IPs)
        multi_sg_db = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.sga",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "sga",
                            "values": {
                                "id": "sg-a",
                                "ingress": [{"from_port": 6543, "to_port": 6543, "protocol": "tcp", "cidr_blocks": ["1.0.0.0/9"]}],
                            },
                        },
                        {
                            "address": "aws_security_group.sgb",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "sgb",
                            "values": {
                                "id": "sg-b",
                                "ingress": [{"from_port": 6543, "to_port": 6543, "protocol": "tcp", "cidr_blocks": ["1.128.0.0/9"]}],
                            },
                        },
                        {
                            "address": "aws_db_instance.db",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "db",
                            "values": {
                                "publicly_accessible": False,
                                "storage_encrypted": True,
                                "vpc_security_group_ids": ["sg-a", "sg-b"],
                            },
                        },
                    ]
                }
            }
        }
        out_multi_sg = ce.extract_terraform(json.dumps(multi_sg_db))
        self.assertIn("assume not has_public_ingress", out_multi_sg)
        self.assertIn("assume has_broad_public_ingress", out_multi_sg)
        self.assertIn("assume not public_db_exposed", out_multi_sg)
        self.assertIn("assume broad_public_db_exposed", out_multi_sg)
        self.assertIn("assume external_db_exposed", out_multi_sg)

    def test_multi_sg_cidr_union_propagation_and_monotonic_implications(self):
        # 1. Reproducer A: 2 SGs (`0.0.0.0/1` + `128.0.0.0/1` on port 5432) attached to 1 `aws_db_instance`
        #    -> full IPv4 union (`0.0.0.0/0`): all 5 exposure flags must be True!
        halves_2sg_db = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.a",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "a",
                            "values": {
                                "id": "sg-a",
                                "ingress": [
                                    {
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["0.0.0.0/1"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_security_group.b",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "b",
                            "values": {
                                "id": "sg-b",
                                "ingress": [
                                    {
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["128.0.0.0/1"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_db_instance.db",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "db",
                            "values": {
                                "publicly_accessible": False,
                                "storage_encrypted": True,
                                "vpc_security_group_ids": ["sg-a", "sg-b"],
                            },
                        },
                    ]
                }
            }
        }
        out_halves_db = ce.extract_terraform(json.dumps(halves_2sg_db))
        self.assertIn("assume has_public_ingress", out_halves_db)
        self.assertIn("assume has_broad_public_ingress", out_halves_db)
        self.assertIn("assume public_db_exposed", out_halves_db)
        self.assertIn("assume broad_public_db_exposed", out_halves_db)
        self.assertIn("assume external_db_exposed", out_halves_db)

        # IPv6 halves (`::/1` + `8000::/1`) on custom DB port across 2 SGs attached to `aws_rds_cluster`
        v6_halves_rds_cluster = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.a",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "a",
                            "values": {
                                "id": "sg-v6-a",
                                "ingress": [
                                    {
                                        "from_port": 6543,
                                        "to_port": 6543,
                                        "protocol": "tcp",
                                        "ipv6_cidr_blocks": ["::/1"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_security_group.b",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "b",
                            "values": {
                                "id": "sg-v6-b",
                                "ingress": [
                                    {
                                        "from_port": 6543,
                                        "to_port": 6543,
                                        "protocol": "tcp",
                                        "ipv6_cidr_blocks": ["8000::/1"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_rds_cluster.cluster",
                            "mode": "managed",
                            "type": "aws_rds_cluster",
                            "name": "cluster",
                            "values": {
                                "storage_encrypted": True,
                                "vpc_security_group_ids": ["sg-v6-a", "sg-v6-b"],
                            },
                        },
                    ]
                }
            }
        }
        out_v6_rds = ce.extract_terraform(json.dumps(v6_halves_rds_cluster))
        self.assertIn("assume has_public_ingress", out_v6_rds)
        self.assertIn("assume has_broad_public_ingress", out_v6_rds)
        self.assertIn("assume public_db_exposed", out_v6_rds)
        self.assertIn("assume broad_public_db_exposed", out_v6_rds)
        self.assertIn("assume external_db_exposed", out_v6_rds)

        # 2. Reproducer B: 256 `/16`s split across 2 SGs attached to 1 `aws_db_instance`
        #    -> `broad_public_db_exposed` AND `has_broad_public_ingress` both True!
        sixteen = [f"11.{i}.0.0/16" for i in range(256)]
        many16_2sg_db = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.a",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "a",
                            "values": {
                                "id": "sg-a",
                                "ingress": [
                                    {
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                        "cidr_blocks": sixteen[:128],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_security_group.b",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "b",
                            "values": {
                                "id": "sg-b",
                                "ingress": [
                                    {
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                        "cidr_blocks": sixteen[128:],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_db_instance.db",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "db",
                            "values": {
                                "publicly_accessible": False,
                                "storage_encrypted": True,
                                "vpc_security_group_ids": ["sg-a", "sg-b"],
                            },
                        },
                    ]
                }
            }
        }
        out_many16_db = ce.extract_terraform(json.dumps(many16_2sg_db))
        self.assertIn("assume not has_public_ingress", out_many16_db)
        self.assertIn("assume has_broad_public_ingress", out_many16_db)
        self.assertIn("assume not public_db_exposed", out_many16_db)
        self.assertIn("assume broad_public_db_exposed", out_many16_db)
        self.assertIn("assume external_db_exposed", out_many16_db)

        # 3. Multi-SG attachment on compute/LB/ECS resources (`aws_instance`, `aws_lb`, `aws_ecs_service`)
        for label, workload_res in (
            (
                "aws_instance_vpc_sgs",
                {
                    "address": "aws_instance.web",
                    "mode": "managed",
                    "type": "aws_instance",
                    "name": "web",
                    "values": {"vpc_security_group_ids": ["sg-a", "sg-b"]},
                },
            ),
            (
                "aws_lb_security_groups",
                {
                    "address": "aws_lb.front",
                    "mode": "managed",
                    "type": "aws_lb",
                    "name": "front",
                    "values": {"security_groups": ["sg-a", "sg-b"]},
                },
            ),
            (
                "aws_ecs_service_net_cfg",
                {
                    "address": "aws_ecs_service.api",
                    "mode": "managed",
                    "type": "aws_ecs_service",
                    "name": "api",
                    "values": {
                        "desired_count": 2,
                        "network_configuration": [{"security_groups": ["sg-a", "sg-b"]}],
                    },
                },
            ),
        ):
            with self.subTest(compute_multi_sg=label):
                plan_halves_web = {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_security_group.a",
                                    "mode": "managed",
                                    "type": "aws_security_group",
                                    "name": "a",
                                    "values": {
                                        "id": "sg-a",
                                        "ingress": [
                                            {
                                                "from_port": 443,
                                                "to_port": 443,
                                                "protocol": "tcp",
                                                "cidr_blocks": ["0.0.0.0/1"],
                                            }
                                        ],
                                    },
                                },
                                {
                                    "address": "aws_security_group.b",
                                    "mode": "managed",
                                    "type": "aws_security_group",
                                    "name": "b",
                                    "values": {
                                        "id": "sg-b",
                                        "ingress": [
                                            {
                                                "from_port": 443,
                                                "to_port": 443,
                                                "protocol": "tcp",
                                                "cidr_blocks": ["128.0.0.0/1"],
                                            }
                                        ],
                                    },
                                },
                                workload_res,
                            ]
                        }
                    }
                }
                out_compute = ce.extract_terraform(json.dumps(plan_halves_web))
                self.assertIn("assume has_public_ingress", out_compute)
                self.assertIn("assume has_broad_public_ingress", out_compute)
                self.assertIn("assume not public_db_exposed", out_compute)
                self.assertIn("assume not broad_public_db_exposed", out_compute)
                self.assertIn("assume not external_db_exposed", out_compute)

        # Two `/1` SGs attached to SEPARATE instances do NOT form a full-internet union on any single resource
        disjoint_instances_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.a",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "a",
                            "values": {
                                "id": "sg-a",
                                "ingress": [
                                    {
                                        "from_port": 443,
                                        "to_port": 443,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["0.0.0.0/1"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_security_group.b",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "b",
                            "values": {
                                "id": "sg-b",
                                "ingress": [
                                    {
                                        "from_port": 443,
                                        "to_port": 443,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["128.0.0.0/1"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_instance.app_a",
                            "mode": "managed",
                            "type": "aws_instance",
                            "name": "app_a",
                            "values": {"vpc_security_group_ids": ["sg-a"]},
                        },
                        {
                            "address": "aws_instance.app_b",
                            "mode": "managed",
                            "type": "aws_instance",
                            "name": "app_b",
                            "values": {"vpc_security_group_ids": ["sg-b"]},
                        },
                    ]
                }
            }
        }
        out_disjoint = ce.extract_terraform(json.dumps(disjoint_instances_plan))
        self.assertIn("assume not has_public_ingress", out_disjoint)
        self.assertIn("assume has_broad_public_ingress", out_disjoint)
        self.assertIn("assume not public_db_exposed", out_disjoint)

        # Monotonic implication when `publicly_accessible: True` sets `public_db_exposed = True`
        pub_flag_only_db = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_db_instance.db",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "db",
                            "values": {"publicly_accessible": True, "storage_encrypted": True},
                        }
                    ]
                }
            }
        }
        out_pub_flag = ce.extract_terraform(json.dumps(pub_flag_only_db))
        self.assertIn("assume public_db_exposed", out_pub_flag)
        self.assertIn("assume broad_public_db_exposed", out_pub_flag)
        self.assertIn("assume external_db_exposed", out_pub_flag)
        self.assertIn("assume has_public_ingress", out_pub_flag)
        self.assertIn("assume has_broad_public_ingress", out_pub_flag)

    def test_aws_sg_prefix_lists_fail_closed_while_empty_defaults_succeed(self):
        # 1. Non-empty `prefix_list_ids` / `prefix_list_id` on inline SG, `aws_security_group_rule`,
        #    and `aws_vpc_security_group_ingress_rule` MUST raise ConfigExtractError (CLI exit 2).
        fail_closed_plans = [
            (
                "inline_sg_prefix_list_ids",
                {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_security_group.sg",
                                    "mode": "managed",
                                    "type": "aws_security_group",
                                    "name": "sg",
                                    "values": {
                                        "id": "sg-a",
                                        "ingress": [
                                            {
                                                "from_port": 5432,
                                                "to_port": 5432,
                                                "protocol": "tcp",
                                                "cidr_blocks": [],
                                                "ipv6_cidr_blocks": [],
                                                "prefix_list_ids": ["pl-12345"],
                                            }
                                        ],
                                    },
                                }
                            ]
                        }
                    }
                },
            ),
            (
                "sg_rule_prefix_list_ids",
                {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_security_group_rule.pl",
                                    "mode": "managed",
                                    "type": "aws_security_group_rule",
                                    "name": "pl",
                                    "values": {
                                        "type": "ingress",
                                        "security_group_id": "sg-a",
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                        "cidr_blocks": [],
                                        "prefix_list_ids": ["pl-12345"],
                                    },
                                }
                            ]
                        }
                    }
                },
            ),
            (
                "vpc_ingress_rule_prefix_list_id",
                {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_vpc_security_group_ingress_rule.pl",
                                    "mode": "managed",
                                    "type": "aws_vpc_security_group_ingress_rule",
                                    "name": "pl",
                                    "values": {
                                        "security_group_id": "sg-a",
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "ip_protocol": "tcp",
                                        "prefix_list_id": "pl-12345",
                                    },
                                }
                            ]
                        }
                    }
                },
            ),
            (
                "after_unknown_inline_sg_prefix_list_ids",
                {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_security_group.sg",
                                    "mode": "managed",
                                    "type": "aws_security_group",
                                    "name": "sg",
                                    "values": {"ingress": [{"from_port": 5432, "to_port": 5432, "protocol": "tcp"}]},
                                }
                            ]
                        }
                    },
                    "resource_changes": [
                        {
                            "address": "aws_security_group.sg",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "sg",
                            "change": {
                                "actions": ["create"],
                                "after_unknown": {"id": True, "ingress": [{"prefix_list_ids": [True]}]},
                            },
                        }
                    ],
                },
            ),
            (
                "after_unknown_sg_rule_prefix_list_ids",
                {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_security_group_rule.pl",
                                    "mode": "managed",
                                    "type": "aws_security_group_rule",
                                    "name": "pl",
                                    "values": {
                                        "type": "ingress",
                                        "security_group_id": "sg-a",
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                    },
                                }
                            ]
                        }
                    },
                    "resource_changes": [
                        {
                            "address": "aws_security_group_rule.pl",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "pl",
                            "change": {
                                "actions": ["create"],
                                "after_unknown": {"id": True, "prefix_list_ids": [True]},
                            },
                        }
                    ],
                },
            ),
            (
                "after_unknown_vpc_rule_prefix_list_id",
                {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_vpc_security_group_ingress_rule.pl",
                                    "mode": "managed",
                                    "type": "aws_vpc_security_group_ingress_rule",
                                    "name": "pl",
                                    "values": {
                                        "security_group_id": "sg-a",
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "ip_protocol": "tcp",
                                    },
                                }
                            ]
                        }
                    },
                    "resource_changes": [
                        {
                            "address": "aws_vpc_security_group_ingress_rule.pl",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "pl",
                            "change": {
                                "actions": ["create"],
                                "after_unknown": {"id": True, "prefix_list_id": True},
                            },
                        }
                    ],
                },
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            for label, plan in fail_closed_plans:
                with self.subTest(prefix_list_fail_closed=label):
                    payload = json.dumps(plan)
                    with self.assertRaises(ce.ConfigExtractError) as ctx:
                        ce.extract_terraform(payload)
                    self.assertIn("opaque", str(ctx.exception).lower())
                    plan_path = td_p / f"{label}.json"
                    plan_path.write_text(payload, encoding="utf-8")
                    proc = run_xiryu("domain", "extract", "terraform", str(plan_path))
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)

        # 2. Empty defaults (`prefix_list_ids: []` / `None`, `prefix_list_id: None` / `""`)
        #    and outbound `egress` prefix lists MUST continue to succeed!
        empty_defaults_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.sg",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "sg",
                            "values": {
                                "id": "sg-a",
                                "ingress": [
                                    {
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["10.0.0.0/16"],
                                        "ipv6_cidr_blocks": [],
                                        "prefix_list_ids": [],
                                    }
                                ],
                                "egress": [
                                    {
                                        "from_port": 443,
                                        "to_port": 443,
                                        "protocol": "tcp",
                                        "cidr_blocks": [],
                                        "prefix_list_ids": ["pl-63a5400a"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_security_group_rule.in_cidr",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "in_cidr",
                            "values": {
                                "type": "ingress",
                                "security_group_id": "sg-a",
                                "from_port": 5432,
                                "to_port": 5432,
                                "protocol": "tcp",
                                "cidr_blocks": ["10.1.0.0/16"],
                                "prefix_list_ids": [],
                            },
                        },
                        {
                            "address": "aws_security_group_rule.out_pl",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "out_pl",
                            "values": {
                                "type": "egress",
                                "security_group_id": "sg-a",
                                "from_port": 443,
                                "to_port": 443,
                                "protocol": "tcp",
                                "prefix_list_ids": ["pl-63a5400a"],
                            },
                        },
                        {
                            "address": "aws_vpc_security_group_ingress_rule.v_null",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "v_null",
                            "values": {
                                "security_group_id": "sg-a",
                                "from_port": 5432,
                                "to_port": 5432,
                                "ip_protocol": "tcp",
                                "cidr_ipv4": "10.2.0.0/16",
                                "prefix_list_id": None,
                            },
                        },
                        {
                            "address": "aws_vpc_security_group_ingress_rule.v_empty",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "v_empty",
                            "values": {
                                "security_group_id": "sg-a",
                                "from_port": 5432,
                                "to_port": 5432,
                                "ip_protocol": "tcp",
                                "cidr_ipv4": "10.3.0.0/16",
                                "prefix_list_id": "",
                            },
                        },
                    ]
                }
            }
        }
        out_empty_defaults = ce.extract_terraform(json.dumps(empty_defaults_plan))
        self.assertIn("assume not has_public_ingress", out_empty_defaults)
        self.assertIn("assume not has_broad_public_ingress", out_empty_defaults)
        self.assertIn("assume not public_db_exposed", out_empty_defaults)
        self.assertIn("assume not broad_public_db_exposed", out_empty_defaults)
        self.assertIn("assume not external_db_exposed", out_empty_defaults)

    def test_aws_default_security_group_db_and_standalone_rules(self):
        # 1. `aws_default_security_group` opening port 5432 to 0.0.0.0/0 attached to `aws_db_instance`
        #    sets all 5 exposure flags to True.
        default_sg_db_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_default_security_group.default",
                            "mode": "managed",
                            "type": "aws_default_security_group",
                            "name": "default",
                            "values": {
                                "id": "sg-def",
                                "ingress": [
                                    {
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["0.0.0.0/0"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_db_instance.db",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "db",
                            "values": {
                                "vpc_security_group_ids": ["sg-def"],
                                "storage_encrypted": True,
                            },
                        },
                    ]
                }
            }
        }
        out_def_db = ce.extract_terraform(json.dumps(default_sg_db_plan))
        self.assertIn("assume has_public_ingress", out_def_db)
        self.assertIn("assume has_broad_public_ingress", out_def_db)
        self.assertIn("assume public_db_exposed", out_def_db)
        self.assertIn("assume broad_public_db_exposed", out_def_db)
        self.assertIn("assume external_db_exposed", out_def_db)

        # 2. Split CIDRs across inline `aws_default_security_group` (`0.0.0.0/1` on custom port 6543)
        #    and standalone `aws_vpc_security_group_ingress_rule` (`128.0.0.0/1` on 6543) attached by
        #    implicit `"default"` SG name on `aws_instance` + by ID on `aws_db_instance`.
        default_sg_split_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_default_security_group.default",
                            "mode": "managed",
                            "type": "aws_default_security_group",
                            "name": "default",
                            "values": {
                                "id": "sg-def",
                                "ingress": [
                                    {
                                        "from_port": 6543,
                                        "to_port": 6543,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["0.0.0.0/1"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_vpc_security_group_ingress_rule.half2",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "half2",
                            "values": {
                                "security_group_id": "sg-def",
                                "from_port": 6543,
                                "to_port": 6543,
                                "ip_protocol": "tcp",
                                "cidr_ipv4": "128.0.0.0/1",
                            },
                        },
                        {
                            "address": "aws_instance.app",
                            "mode": "managed",
                            "type": "aws_instance",
                            "name": "app",
                            "values": {"security_groups": ["default"]},
                        },
                        {
                            "address": "aws_db_instance.db",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "db",
                            "values": {"vpc_security_group_ids": ["sg-def"], "storage_encrypted": True},
                        },
                    ]
                }
            }
        }
        out_def_split = ce.extract_terraform(json.dumps(default_sg_split_plan))
        self.assertIn("assume has_public_ingress", out_def_split)
        self.assertIn("assume has_broad_public_ingress", out_def_split)
        self.assertIn("assume public_db_exposed", out_def_split)
        self.assertIn("assume broad_public_db_exposed", out_def_split)
        self.assertIn("assume external_db_exposed", out_def_split)

    def test_sg_name_resolution_vpc_disambiguation_and_fail_closed_errors(self):
        # 1. `aws_instance.security_groups = ["web-a", "web-b"]` multi-SG union by SG `name`
        inst_by_name_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.a",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "a",
                            "values": {
                                "id": "sg-a",
                                "name": "web-a",
                                "ingress": [
                                    {"from_port": 22, "to_port": 22, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/1"]}
                                ],
                            },
                        },
                        {
                            "address": "aws_security_group.b",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "b",
                            "values": {
                                "id": "sg-b",
                                "name": "web-b",
                                "ingress": [
                                    {"from_port": 22, "to_port": 22, "protocol": "tcp", "cidr_blocks": ["128.0.0.0/1"]}
                                ],
                            },
                        },
                        {
                            "address": "aws_instance.web",
                            "mode": "managed",
                            "type": "aws_instance",
                            "name": "web",
                            "values": {"security_groups": ["web-a", "web-b"]},
                        },
                    ]
                }
            }
        }
        out_by_name = ce.extract_terraform(json.dumps(inst_by_name_plan))
        self.assertIn("assume has_public_ingress", out_by_name)
        self.assertIn("assume has_broad_public_ingress", out_by_name)
        self.assertIn("assume not public_db_exposed", out_by_name)
        self.assertIn("assume not broad_public_db_exposed", out_by_name)
        self.assertIn("assume not external_db_exposed", out_by_name)

        # 2. Duplicate SG `name` across distinct VPCs succeeds when disambiguated by `vpc_id` / `subnet_id`,
        #    and fails closed with ConfigExtractError when resource VPC is absent or ambiguous!
        dup_sgs = [
            {
                "address": "aws_subnet.sub1",
                "mode": "managed",
                "type": "aws_subnet",
                "name": "sub1",
                "values": {"id": "subnet-1", "vpc_id": "vpc-1"},
            },
            {
                "address": "aws_security_group.vpc1_web",
                "mode": "managed",
                "type": "aws_security_group",
                "name": "vpc1_web",
                "values": {
                    "id": "sg-v1",
                    "name": "shared-web",
                    "vpc_id": "vpc-1",
                    "ingress": [{"from_port": 443, "to_port": 443, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/1"]}],
                },
            },
            {
                "address": "aws_security_group.vpc1_web_b",
                "mode": "managed",
                "type": "aws_security_group",
                "name": "vpc1_web_b",
                "values": {
                    "id": "sg-v1b",
                    "name": "shared-web-b",
                    "vpc_id": "vpc-1",
                    "ingress": [{"from_port": 443, "to_port": 443, "protocol": "tcp", "cidr_blocks": ["128.0.0.0/1"]}],
                },
            },
            {
                "address": "aws_security_group.vpc2_web",
                "mode": "managed",
                "type": "aws_security_group",
                "name": "vpc2_web",
                "values": {
                    "id": "sg-v2",
                    "name": "shared-web",
                    "vpc_id": "vpc-2",
                    "ingress": [{"from_port": 443, "to_port": 443, "protocol": "tcp", "cidr_blocks": ["10.0.0.0/8"]}],
                },
            },
        ]
        disambiguated_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *dup_sgs,
                        {
                            "address": "aws_instance.app",
                            "mode": "managed",
                            "type": "aws_instance",
                            "name": "app",
                            "values": {
                                "subnet_id": "subnet-1",
                                "security_groups": ["shared-web", "shared-web-b"],
                            },
                        },
                    ]
                }
            }
        }
        out_disambig = ce.extract_terraform(json.dumps(disambiguated_plan))
        self.assertIn("assume has_public_ingress", out_disambig)
        self.assertIn("assume has_broad_public_ingress", out_disambig)

        # Ambiguous SG `name` (missing resource `vpc_id` or two SGs with same name in same/unknown VPC) -> ConfigExtractError
        ambiguous_no_vpc_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *dup_sgs,
                        {
                            "address": "aws_instance.app",
                            "mode": "managed",
                            "type": "aws_instance",
                            "name": "app",
                            "values": {"security_groups": ["shared-web"]},
                        },
                    ]
                }
            }
        }
        with self.assertRaisesRegex(ce.ConfigExtractError, "ambiguous security group name"):
            ce.extract_terraform(json.dumps(ambiguous_no_vpc_plan))

        # Wrong-VPC SG `name` (`vpc-2` instance referencing `vpc-1`-only SG `"shared-web-b"`) -> ConfigExtractError
        wrong_vpc_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *dup_sgs,
                        {
                            "address": "aws_instance.app",
                            "mode": "managed",
                            "type": "aws_instance",
                            "name": "app",
                            "values": {"vpc_id": "vpc-2", "security_groups": ["shared-web-b"]},
                        },
                    ]
                }
            }
        }
        with self.assertRaisesRegex(ce.ConfigExtractError, "different VPC"):
            ce.extract_terraform(json.dumps(wrong_vpc_plan))

        # Unresolved SG ID / name on DB or compute resource -> ConfigExtractError (CLI exit 2)
        unresolved_cases = [
            (
                "unresolved_db_sg_id",
                {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_db_instance.db",
                                    "mode": "managed",
                                    "type": "aws_db_instance",
                                    "name": "db",
                                    "values": {
                                        "vpc_security_group_ids": ["sg-external-not-in-plan"],
                                        "storage_encrypted": True,
                                    },
                                }
                            ]
                        }
                    }
                },
            ),
            (
                "unresolved_instance_sg_name",
                {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_security_group.a",
                                    "mode": "managed",
                                    "type": "aws_security_group",
                                    "name": "a",
                                    "values": {"id": "sg-a", "name": "web-a", "ingress": []},
                                },
                                {
                                    "address": "aws_instance.web",
                                    "mode": "managed",
                                    "type": "aws_instance",
                                    "name": "web",
                                    "values": {"security_groups": ["web-a", "missing-web-b"]},
                                },
                            ]
                        }
                    }
                },
            ),
            (
                "unresolved_cfg_ref_sg",
                {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_db_instance.db",
                                    "mode": "managed",
                                    "type": "aws_db_instance",
                                    "name": "db",
                                    "values": {"storage_encrypted": True},
                                }
                            ]
                        }
                    },
                    "configuration": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_db_instance.db",
                                    "expressions": {
                                        "vpc_security_group_ids": {
                                            "references": ["aws_security_group.nonexistent.id"]
                                        }
                                    },
                                }
                            ]
                        }
                    },
                },
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            for label, bad_plan in unresolved_cases:
                with self.subTest(unresolved_sg=label):
                    payload = json.dumps(bad_plan)
                    with self.assertRaises(ce.ConfigExtractError):
                        ce.extract_terraform(payload)
                    p_file = td_p / f"{label}.json"
                    p_file.write_text(payload, encoding="utf-8")
                    proc = run_xiryu("domain", "extract", "terraform", str(p_file))
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)

    def test_opensearch_msk_elasticache_memcached_and_eni_sg_attachments(self):
        def _two_half_sgs(port: int) -> list[dict]:
            return [
                {
                    "address": "aws_security_group.a",
                    "mode": "managed",
                    "type": "aws_security_group",
                    "name": "a",
                    "values": {
                        "id": "sg-a",
                        "name": "sg-name-a",
                        "ingress": [
                            {"from_port": port, "to_port": port, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/1"]}
                        ],
                    },
                },
                {
                    "address": "aws_security_group.b",
                    "mode": "managed",
                    "type": "aws_security_group",
                    "name": "b",
                    "values": {
                        "id": "sg-b",
                        "name": "sg-name-b",
                        "ingress": [
                            {"from_port": port, "to_port": port, "protocol": "tcp", "cidr_blocks": ["128.0.0.0/1"]}
                        ],
                    },
                },
            ]

        # 1. `aws_opensearch_domain` & `aws_elasticsearch_domain` `vpc_options[].security_group_ids` (ports 443 & 9200)
        for domain_type, port in (("aws_opensearch_domain", 443), ("aws_elasticsearch_domain", 9200)):
            with self.subTest(domain_type=domain_type, port=port):
                os_plan = {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                *_two_half_sgs(port),
                                {
                                    "address": f"{domain_type}.search",
                                    "mode": "managed",
                                    "type": domain_type,
                                    "name": "search",
                                    "values": {"vpc_options": [{"security_group_ids": ["sg-a", "sg-b"]}]},
                                },
                            ]
                        }
                    }
                }
                out_os = ce.extract_terraform(json.dumps(os_plan))
                self.assertIn("assume has_public_ingress", out_os)
                self.assertIn("assume has_broad_public_ingress", out_os)
                self.assertIn("assume public_db_exposed", out_os)
                self.assertIn("assume broad_public_db_exposed", out_os)
                self.assertIn("assume external_db_exposed", out_os)

        # `aws_elasticache_cluster` with Memcached port 11211 -> treated as DB/data-store
        memcached_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *_two_half_sgs(11211),
                        {
                            "address": "aws_elasticache_cluster.mc",
                            "mode": "managed",
                            "type": "aws_elasticache_cluster",
                            "name": "mc",
                            "values": {"security_group_ids": ["sg-a", "sg-b"]},
                        },
                    ]
                }
            }
        }
        out_mc = ce.extract_terraform(json.dumps(memcached_plan))
        self.assertIn("assume public_db_exposed", out_mc)
        self.assertIn("assume broad_public_db_exposed", out_mc)
        self.assertIn("assume external_db_exposed", out_mc)
        self.assertIn("assume has_public_ingress", out_mc)
        self.assertIn("assume has_broad_public_ingress", out_mc)

        # 2. `aws_msk_cluster.broker_node_group_info[].security_groups` multi-SG CIDR union
        msk_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *_two_half_sgs(9092),
                        {
                            "address": "aws_msk_cluster.kafka",
                            "mode": "managed",
                            "type": "aws_msk_cluster",
                            "name": "kafka",
                            "values": {"broker_node_group_info": [{"security_groups": ["sg-a", "sg-b"]}]},
                        },
                    ]
                }
            }
        }
        out_msk = ce.extract_terraform(json.dumps(msk_plan))
        self.assertIn("assume has_public_ingress", out_msk)
        self.assertIn("assume has_broad_public_ingress", out_msk)
        self.assertIn("assume not public_db_exposed", out_msk)

        # 3. Multiple `aws_network_interface_sg_attachment` on one ENI + inline `aws_network_interface.security_groups`
        #    + propagation across two ENIs attached to an `aws_instance`.
        eni_multi_attach_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *_two_half_sgs(22),
                        {
                            "address": "aws_network_interface.eni",
                            "mode": "managed",
                            "type": "aws_network_interface",
                            "name": "eni",
                            "values": {"id": "eni-1"},
                        },
                        {
                            "address": "aws_network_interface_sg_attachment.att_a",
                            "mode": "managed",
                            "type": "aws_network_interface_sg_attachment",
                            "name": "att_a",
                            "values": {"security_group_id": "sg-a", "network_interface_id": "eni-1"},
                        },
                        {
                            "address": "aws_network_interface_sg_attachment.att_b",
                            "mode": "managed",
                            "type": "aws_network_interface_sg_attachment",
                            "name": "att_b",
                            "values": {"security_group_id": "sg-b", "network_interface_id": "eni-1"},
                        },
                    ]
                }
            }
        }
        out_eni = ce.extract_terraform(json.dumps(eni_multi_attach_plan))
        self.assertIn("assume has_public_ingress", out_eni)
        self.assertIn("assume has_broad_public_ingress", out_eni)
        self.assertIn("assume not public_db_exposed", out_eni)

        # Two separate ENIs (each holding one `/1` SG on DB port 5432) attached to a single `aws_instance`
        # -> propagates & unions across the instance's ENIs and maintains monotonic tier implications!
        two_enis_on_instance_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *_two_half_sgs(5432),
                        {
                            "address": "aws_network_interface.eni1",
                            "mode": "managed",
                            "type": "aws_network_interface",
                            "name": "eni1",
                            "values": {"id": "eni-1", "security_groups": ["sg-a"]},
                        },
                        {
                            "address": "aws_network_interface.eni2",
                            "mode": "managed",
                            "type": "aws_network_interface",
                            "name": "eni2",
                            "values": {"id": "eni-2"},
                        },
                        {
                            "address": "aws_network_interface_sg_attachment.att2",
                            "mode": "managed",
                            "type": "aws_network_interface_sg_attachment",
                            "name": "att2",
                            "values": {"security_group_id": "sg-b", "network_interface_id": "eni-2"},
                        },
                        {
                            "address": "aws_instance.box",
                            "mode": "managed",
                            "type": "aws_instance",
                            "name": "box",
                            "values": {
                                "network_interface": [
                                    {"network_interface_id": "eni-1", "device_index": 0},
                                    {"network_interface_id": "eni-2", "device_index": 1},
                                ]
                            },
                        },
                    ]
                }
            }
        }
        out_two_enis = ce.extract_terraform(json.dumps(two_enis_on_instance_plan))
        self.assertIn("assume public_db_exposed", out_two_enis)
        self.assertIn("assume broad_public_db_exposed", out_two_enis)
        self.assertIn("assume external_db_exposed", out_two_enis)
        self.assertIn("assume has_public_ingress", out_two_enis)
        self.assertIn("assume has_broad_public_ingress", out_two_enis)

        # Fail-closed ENI attachment errors (unresolved `network_interface_id`, unresolved `security_group_id`, unknown attrs)
        for bad_eni_label, bad_att_res, extra_rc in (
            (
                "unresolved_eni_id",
                {
                    "address": "aws_network_interface_sg_attachment.bad",
                    "mode": "managed",
                    "type": "aws_network_interface_sg_attachment",
                    "name": "bad",
                    "values": {"security_group_id": "sg-a", "network_interface_id": "eni-missing"},
                },
                None,
            ),
            (
                "unresolved_sg_on_eni_att",
                {
                    "address": "aws_network_interface_sg_attachment.bad",
                    "mode": "managed",
                    "type": "aws_network_interface_sg_attachment",
                    "name": "bad",
                    "values": {"security_group_id": "sg-missing", "network_interface_id": "eni-1"},
                },
                None,
            ),
            (
                "unknown_eni_id_on_att",
                {
                    "address": "aws_network_interface_sg_attachment.bad",
                    "mode": "managed",
                    "type": "aws_network_interface_sg_attachment",
                    "name": "bad",
                    "values": {"security_group_id": "sg-a"},
                },
                [
                    {
                        "address": "aws_network_interface_sg_attachment.bad",
                        "mode": "managed",
                        "type": "aws_network_interface_sg_attachment",
                        "name": "bad",
                        "change": {"actions": ["create"], "after_unknown": {"id": True, "network_interface_id": True}},
                    }
                ],
            ),
        ):
            with self.subTest(bad_eni=bad_eni_label):
                bad_eni_plan: dict = {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                *_two_half_sgs(22),
                                {
                                    "address": "aws_network_interface.eni",
                                    "mode": "managed",
                                    "type": "aws_network_interface",
                                    "name": "eni",
                                    "values": {"id": "eni-1"},
                                },
                                bad_att_res,
                            ]
                        }
                    }
                }
                if extra_rc is not None:
                    bad_eni_plan["resource_changes"] = extra_rc
                with self.assertRaises(ce.ConfigExtractError):
                    ce.extract_terraform(json.dumps(bad_eni_plan))

    def test_gcp_network_canonicalization_across_firewall_cloud_sql_and_compute(self):
        for net_variant in (
            "default",
            "global/networks/default",
            "projects/p/global/networks/default",
            "https://www.googleapis.com/compute/v1/projects/p/global/networks/default",
        ):
            self.assertEqual(ce._canonical_gcp_network(net_variant), "default")

        # 1. Two `google_compute_firewall` rules on `"default"` vs full `self_link` URL union to `0.0.0.0/0`
        gcp_fw_selflink_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_compute_firewall.fw_a",
                            "mode": "managed",
                            "type": "google_compute_firewall",
                            "name": "fw_a",
                            "values": {
                                "direction": "INGRESS",
                                "network": "default",
                                "source_ranges": ["0.0.0.0/1"],
                                "allow": [{"protocol": "tcp", "ports": ["5432"]}],
                            },
                        },
                        {
                            "address": "google_compute_firewall.fw_b",
                            "mode": "managed",
                            "type": "google_compute_firewall",
                            "name": "fw_b",
                            "values": {
                                "direction": "INGRESS",
                                "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/default",
                                "source_ranges": ["128.0.0.0/1"],
                                "allow": [{"protocol": "tcp", "ports": ["5432"]}],
                            },
                        },
                    ]
                }
            }
        }
        out_gcp_fw = ce.extract_terraform(json.dumps(gcp_fw_selflink_plan))
        self.assertIn("assume has_public_ingress", out_gcp_fw)
        self.assertIn("assume has_broad_public_ingress", out_gcp_fw)
        self.assertIn("assume public_db_exposed", out_gcp_fw)
        self.assertIn("assume broad_public_db_exposed", out_gcp_fw)
        self.assertIn("assume external_db_exposed", out_gcp_fw)

        # 2. `google_sql_database_instance` using `self_link` `private_network` matches `network="prod-vpc"` firewall
        gcp_sql_net_match_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_compute_firewall.db_half",
                            "mode": "managed",
                            "type": "google_compute_firewall",
                            "name": "db_half",
                            "values": {
                                "direction": "INGRESS",
                                "network": "prod-vpc",
                                "source_ranges": ["0.0.0.0/1"],
                                "allow": [{"protocol": "tcp", "ports": ["5432"]}],
                            },
                        },
                        {
                            "address": "google_sql_database_instance.db",
                            "mode": "managed",
                            "type": "google_sql_database_instance",
                            "name": "db",
                            "values": {
                                "settings": [
                                    {
                                        "ip_configuration": [
                                            {
                                                "ipv4_enabled": False,
                                                "private_network": "https://www.googleapis.com/compute/v1/projects/my-proj/global/networks/prod-vpc",
                                                "authorized_networks": [{"name": "upper", "value": "128.0.0.0/1"}],
                                            }
                                        ]
                                    }
                                ]
                            },
                        },
                    ]
                }
            }
        }
        out_gcp_sql = ce.extract_terraform(json.dumps(gcp_sql_net_match_plan))
        self.assertIn("assume public_db_exposed", out_gcp_sql)
        self.assertIn("assume has_public_ingress", out_gcp_sql)

        # 3. `google_compute_subnetwork` + `google_compute_instance` matching firewall across canonicalized network paths
        gcp_vm_subnetwork_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_compute_subnetwork.sub_a",
                            "mode": "managed",
                            "type": "google_compute_subnetwork",
                            "name": "sub_a",
                            "values": {
                                "name": "sub-a",
                                "network": "projects/p/global/networks/vpc-a",
                                "self_link": "https://www.googleapis.com/compute/v1/projects/p/regions/us-central1/subnetworks/sub-a",
                            },
                        },
                        {
                            "address": "google_compute_firewall.fw_a",
                            "mode": "managed",
                            "type": "google_compute_firewall",
                            "name": "fw_a",
                            "values": {
                                "direction": "INGRESS",
                                "network": "vpc-a",
                                "source_ranges": ["0.0.0.0/1"],
                                "allow": [{"protocol": "tcp", "ports": ["443"]}],
                            },
                        },
                        {
                            "address": "google_compute_firewall.fw_b",
                            "mode": "managed",
                            "type": "google_compute_firewall",
                            "name": "fw_b",
                            "values": {
                                "direction": "INGRESS",
                                "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/vpc-b",
                                "source_ranges": ["128.0.0.0/1"],
                                "allow": [{"protocol": "tcp", "ports": ["443"]}],
                            },
                        },
                        {
                            "address": "google_compute_instance.vm",
                            "mode": "managed",
                            "type": "google_compute_instance",
                            "name": "vm",
                            "values": {
                                "network_interface": [
                                    {
                                        "subnetwork": "https://www.googleapis.com/compute/v1/projects/p/regions/us-central1/subnetworks/sub-a"
                                    },
                                    {"network": "global/networks/vpc-b"},
                                ]
                            },
                        },
                    ]
                }
            }
        }
        out_gcp_vm = ce.extract_terraform(json.dumps(gcp_vm_subnetwork_plan))
        self.assertIn("assume has_public_ingress", out_gcp_vm)
        self.assertIn("assume has_broad_public_ingress", out_gcp_vm)
        self.assertIn("assume not public_db_exposed", out_gcp_vm)

    def test_ambiguous_rule_sg_refs_azure_rg_nsg_keying_and_gcp_missing_source_fail_closed(self):
        # 1. Major 1: `aws_security_group_rule` and `aws_vpc_security_group_ingress_rule` (plus ENI attachments)
        #    with `after_unknown: {"security_group_id": True}` (or omitted) and multiple candidate SG refs
        #    `[aws_instance.x, aws_security_group.a, aws_security_group.b]` MUST raise ConfigExtractError (exit 2),
        #    never silently picking `candidates[0]`!
        cond_refs = {
            "references": [
                "aws_instance.x.id",
                "aws_instance.x",
                "aws_security_group.a.id",
                "aws_security_group.a",
                "aws_security_group.b.id",
                "aws_security_group.b",
            ]
        }
        base_sgs_and_db = [
            {
                "address": "aws_security_group.a",
                "mode": "managed",
                "type": "aws_security_group",
                "name": "a",
                "values": {"id": "sg-a", "ingress": []},
            },
            {
                "address": "aws_security_group.b",
                "mode": "managed",
                "type": "aws_security_group",
                "name": "b",
                "values": {
                    "id": "sg-b",
                    "ingress": [
                        {"from_port": 5432, "to_port": 5432, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/1"]}
                    ],
                },
            },
            {
                "address": "aws_instance.x",
                "mode": "managed",
                "type": "aws_instance",
                "name": "x",
                "values": {},
            },
            {
                "address": "aws_db_instance.d",
                "mode": "managed",
                "type": "aws_db_instance",
                "name": "d",
                "values": {"vpc_security_group_ids": ["sg-b"], "storage_encrypted": True},
            },
        ]
        ambiguous_sg_rule_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *base_sgs_and_db,
                        {
                            "address": "aws_security_group_rule.r",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "r",
                            "values": {
                                "type": "ingress",
                                "from_port": 5432,
                                "to_port": 5432,
                                "protocol": "tcp",
                                "cidr_blocks": ["128.0.0.0/1"],
                            },
                        },
                    ]
                }
            },
            "resource_changes": [
                {
                    "address": "aws_security_group_rule.r",
                    "mode": "managed",
                    "type": "aws_security_group_rule",
                    "name": "r",
                    "change": {
                        "actions": ["create"],
                        "after": {
                            "type": "ingress",
                            "from_port": 5432,
                            "to_port": 5432,
                            "protocol": "tcp",
                            "cidr_blocks": ["128.0.0.0/1"],
                        },
                        "after_unknown": {"security_group_id": True},
                    },
                }
            ],
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group_rule.r",
                            "expressions": {"security_group_id": cond_refs},
                        }
                    ]
                }
            },
        }
        ambiguous_vpc_rule_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *base_sgs_and_db,
                        {
                            "address": "aws_vpc_security_group_ingress_rule.r",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "r",
                            "values": {
                                "from_port": 5432,
                                "to_port": 5432,
                                "ip_protocol": "tcp",
                                "cidr_ipv4": "128.0.0.0/1",
                            },
                        },
                    ]
                }
            },
            "resource_changes": [
                {
                    "address": "aws_vpc_security_group_ingress_rule.r",
                    "mode": "managed",
                    "type": "aws_vpc_security_group_ingress_rule",
                    "name": "r",
                    "change": {
                        "actions": ["create"],
                        "after": {
                            "from_port": 5432,
                            "to_port": 5432,
                            "ip_protocol": "tcp",
                            "cidr_ipv4": "128.0.0.0/1",
                        },
                        "after_unknown": {"security_group_id": True},
                    },
                }
            ],
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_vpc_security_group_ingress_rule.r",
                            "expressions": {"security_group_id": cond_refs},
                        }
                    ]
                }
            },
        }
        # Also test without `resource_changes` (config-only ambiguous refs) and ENI attachment > 1 target refs
        ambiguous_rule_no_rc_plan = {
            "planned_values": ambiguous_sg_rule_plan["planned_values"],
            "configuration": ambiguous_sg_rule_plan["configuration"],
        }
        zero_sg_ref_rule_plan = {
            "planned_values": ambiguous_sg_rule_plan["planned_values"],
            "resource_changes": ambiguous_sg_rule_plan["resource_changes"],
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group_rule.r",
                            "expressions": {"security_group_id": {"references": ["aws_instance.x.id"]}},
                        }
                    ]
                }
            },
        }
        ambiguous_eni_att_sg_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *base_sgs_and_db,
                        {
                            "address": "aws_network_interface.e1",
                            "mode": "managed",
                            "type": "aws_network_interface",
                            "name": "e1",
                            "values": {"id": "eni-1"},
                        },
                        {
                            "address": "aws_network_interface_sg_attachment.att",
                            "mode": "managed",
                            "type": "aws_network_interface_sg_attachment",
                            "name": "att",
                            "values": {"network_interface_id": "eni-1"},
                        },
                    ]
                }
            },
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_network_interface_sg_attachment.att",
                            "expressions": {"security_group_id": cond_refs},
                        }
                    ]
                }
            },
        }
        ambiguous_eni_att_eni_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *base_sgs_and_db,
                        {
                            "address": "aws_network_interface.e1",
                            "mode": "managed",
                            "type": "aws_network_interface",
                            "name": "e1",
                            "values": {"id": "eni-1"},
                        },
                        {
                            "address": "aws_network_interface.e2",
                            "mode": "managed",
                            "type": "aws_network_interface",
                            "name": "e2",
                            "values": {"id": "eni-2"},
                        },
                        {
                            "address": "aws_network_interface_sg_attachment.att",
                            "mode": "managed",
                            "type": "aws_network_interface_sg_attachment",
                            "name": "att",
                            "values": {"security_group_id": "sg-a"},
                        },
                    ]
                }
            },
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_network_interface_sg_attachment.att",
                            "expressions": {
                                "network_interface_id": {
                                    "references": [
                                        "aws_network_interface.e1.id",
                                        "aws_network_interface.e2.id",
                                    ]
                                }
                            },
                        }
                    ]
                }
            },
        }

        # 2. Major 2: Two Azure resource groups `rg1` and `rg2` each having `azurerm_network_security_group`
        #    named `"nsg"` where `rg1/nsg` opens `0.0.0.0/0` (split `0.0.0.0/1` + standalone rule `128.0.0.0/1`)
        #    -> `has_public_ingress = 1` and `public_db_exposed = 1`!
        def _az_rule(name: str, pfx: str, port: str = "5432") -> dict:
            return {
                "name": name,
                "priority": 100,
                "direction": "Inbound",
                "access": "Allow",
                "protocol": "Tcp",
                "source_port_range": "*",
                "destination_port_range": port,
                "source_address_prefix": pfx,
                "destination_address_prefix": "*",
            }

        az_2rg_rg1_public_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_group.a",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "a",
                            "values": {
                                "name": "nsg",
                                "resource_group_name": "rg1",
                                "security_rule": [_az_rule("r1", "0.0.0.0/1")],
                            },
                        },
                        {
                            "address": "azurerm_network_security_group.z",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "z",
                            "values": {
                                "name": "nsg",
                                "resource_group_name": "rg2",
                                "security_rule": [],
                            },
                        },
                        {
                            "address": "azurerm_network_security_rule.r",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r",
                            "values": {
                                **_az_rule("r2", "128.0.0.0/1"),
                                "network_security_group_name": "NSG",
                                "resource_group_name": "RG1",
                            },
                        },
                    ]
                }
            }
        }
        out_az_2rg = ce.extract_terraform(json.dumps(az_2rg_rg1_public_plan))
        self.assertIn("assume has_public_ingress", out_az_2rg)
        self.assertIn("assume has_broad_public_ingress", out_az_2rg)
        self.assertIn("assume public_db_exposed", out_az_2rg)
        self.assertIn("assume broad_public_db_exposed", out_az_2rg)
        self.assertIn("assume external_db_exposed", out_az_2rg)

        # Conversely, if `rg1/nsg` has `0.0.0.0/1` and `rg2/nsg` gets `128.0.0.0/1`, they stay separate!
        az_2rg_separate_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        az_2rg_rg1_public_plan["planned_values"]["root_module"]["resources"][0],
                        az_2rg_rg1_public_plan["planned_values"]["root_module"]["resources"][1],
                        {
                            "address": "azurerm_network_security_rule.r_rg2",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r_rg2",
                            "values": {
                                **_az_rule("r2", "128.0.0.0/1"),
                                "network_security_group_name": "nsg",
                                "resource_group_name": "rg2",
                            },
                        },
                    ]
                }
            }
        }
        out_az_sep = ce.extract_terraform(json.dumps(az_2rg_separate_plan))
        self.assertIn("assume not has_public_ingress", out_az_sep)
        self.assertIn("assume has_broad_public_ingress", out_az_sep)
        self.assertIn("assume not public_db_exposed", out_az_sep)
        self.assertIn("assume broad_public_db_exposed", out_az_sep)

        # Azure DB (`azurerm_postgresql_flexible_server`) attached via `delegated_subnet_id` to subnet associated
        # with `rg1/nsg` (where `rg1/nsg` opens `0.0.0.0/0` on custom port 15432 via standalone rule while `rg2/nsg`
        # is empty) -> `public_db_exposed = 1`!
        az_db_attached_rg1_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_group.a",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "a",
                            "values": {
                                "id": "/subscriptions/s/resourceGroups/rg1/providers/Microsoft.Network/networkSecurityGroups/nsg",
                                "name": "nsg",
                                "resource_group_name": "rg1",
                                "security_rule": [],
                            },
                        },
                        {
                            "address": "azurerm_network_security_group.z",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "z",
                            "values": {
                                "id": "/subscriptions/s/resourceGroups/rg2/providers/Microsoft.Network/networkSecurityGroups/nsg",
                                "name": "nsg",
                                "resource_group_name": "rg2",
                                "security_rule": [],
                            },
                        },
                        {
                            "address": "azurerm_network_security_rule.open_custom_port",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "open_custom_port",
                            "values": {
                                **_az_rule("r_open", "0.0.0.0/0", port="15432"),
                                "network_security_group_name": "nsg",
                                "resource_group_name": "rg1",
                            },
                        },
                        {
                            "address": "azurerm_subnet.db_sub",
                            "mode": "managed",
                            "type": "azurerm_subnet",
                            "name": "db_sub",
                            "values": {"id": "/subscriptions/s/resourceGroups/rg1/providers/Microsoft.Network/virtualNetworks/v/subnets/db"},
                        },
                        {
                            "address": "azurerm_subnet_network_security_group_association.sub_assoc",
                            "mode": "managed",
                            "type": "azurerm_subnet_network_security_group_association",
                            "name": "sub_assoc",
                            "values": {
                                "subnet_id": "/subscriptions/s/resourceGroups/rg1/providers/Microsoft.Network/virtualNetworks/v/subnets/db",
                                "network_security_group_id": "/subscriptions/s/resourceGroups/RG1/providers/Microsoft.Network/networkSecurityGroups/NSG",
                            },
                        },
                        {
                            "address": "azurerm_postgresql_flexible_server.pg",
                            "mode": "managed",
                            "type": "azurerm_postgresql_flexible_server",
                            "name": "pg",
                            "values": {
                                "delegated_subnet_id": "/subscriptions/s/resourceGroups/rg1/providers/Microsoft.Network/virtualNetworks/v/subnets/db"
                            },
                        },
                    ]
                }
            }
        }
        out_az_db = ce.extract_terraform(json.dumps(az_db_attached_rg1_plan))
        self.assertIn("assume has_public_ingress", out_az_db)
        self.assertIn("assume public_db_exposed", out_az_db)

        # Duplicate Azure `(rg, name)`, unresolved NSG rule target, and ambiguous Azure subnet NSG ref -> fail closed
        az_dup_rg_name_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_group.a",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "a",
                            "values": {"name": "nsg", "resource_group_name": "rg1", "security_rule": []},
                        },
                        {
                            "address": "azurerm_network_security_group.b",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "b",
                            "values": {"name": "NSG", "resource_group_name": "RG1", "security_rule": []},
                        },
                    ]
                }
            }
        }
        az_unresolved_rule_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        az_2rg_rg1_public_plan["planned_values"]["root_module"]["resources"][0],
                        {
                            "address": "azurerm_network_security_rule.r_bad_rg",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r_bad_rg",
                            "values": {
                                **_az_rule("r_bad", "0.0.0.0/0"),
                                "network_security_group_name": "nsg",
                                "resource_group_name": "rg_nonexistent",
                            },
                        },
                    ]
                }
            }
        }
        az_ambig_assoc_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        az_2rg_rg1_public_plan["planned_values"]["root_module"]["resources"][0],
                        az_2rg_rg1_public_plan["planned_values"]["root_module"]["resources"][1],
                        {
                            "address": "azurerm_subnet.s1",
                            "mode": "managed",
                            "type": "azurerm_subnet",
                            "name": "s1",
                            "values": {"id": "sub-1"},
                        },
                        {
                            "address": "azurerm_subnet_network_security_group_association.assoc",
                            "mode": "managed",
                            "type": "azurerm_subnet_network_security_group_association",
                            "name": "assoc",
                            "values": {"subnet_id": "sub-1"},
                        },
                    ]
                }
            },
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_subnet_network_security_group_association.assoc",
                            "expressions": {
                                "network_security_group_id": {
                                    "references": [
                                        "azurerm_network_security_group.a.id",
                                        "azurerm_network_security_group.z.id",
                                    ]
                                }
                            },
                        }
                    ]
                }
            },
        }

        # 3. Minor: GCP `INGRESS` allow `google_compute_firewall` missing all of
        #    `source_ranges`, `source_tags`, and `source_service_accounts` -> ConfigExtractError (exit 2)!
        gcp_no_source_explicit_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_compute_firewall.fw_no_src",
                            "mode": "managed",
                            "type": "google_compute_firewall",
                            "name": "fw_no_src",
                            "values": {
                                "direction": "INGRESS",
                                "network": "default",
                                "allow": [{"protocol": "tcp", "ports": ["5432"]}],
                            },
                        }
                    ]
                }
            }
        }
        gcp_no_source_default_dir_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_compute_firewall.fw_default_dir",
                            "mode": "managed",
                            "type": "google_compute_firewall",
                            "name": "fw_default_dir",
                            "values": {
                                "network": "default",
                                "source_ranges": [],
                                "source_tags": [],
                                "source_service_accounts": [],
                                "allow": [{"protocol": "tcp", "ports": ["443"]}],
                            },
                        }
                    ]
                }
            }
        }
        gcp_unknown_source_plan = {
            "planned_values": gcp_no_source_explicit_plan["planned_values"],
            "resource_changes": [
                {
                    "address": "google_compute_firewall.fw_no_src",
                    "mode": "managed",
                    "type": "google_compute_firewall",
                    "name": "fw_no_src",
                    "change": {
                        "actions": ["create"],
                        "after_unknown": {"source_ranges": True},
                    },
                }
            ],
        }

        fail_closed_plans = [
            ("ambiguous_aws_sg_rule", ambiguous_sg_rule_plan),
            ("ambiguous_aws_vpc_ingress_rule", ambiguous_vpc_rule_plan),
            ("ambiguous_aws_sg_rule_no_rc", ambiguous_rule_no_rc_plan),
            ("zero_sg_ref_aws_sg_rule", zero_sg_ref_rule_plan),
            ("ambiguous_eni_att_sg", ambiguous_eni_att_sg_plan),
            ("ambiguous_eni_att_eni", ambiguous_eni_att_eni_plan),
            ("az_dup_rg_name", az_dup_rg_name_plan),
            ("az_unresolved_rule", az_unresolved_rule_plan),
            ("az_ambig_assoc", az_ambig_assoc_plan),
            ("gcp_no_source_explicit", gcp_no_source_explicit_plan),
            ("gcp_no_source_default_dir", gcp_no_source_default_dir_plan),
            ("gcp_unknown_source", gcp_unknown_source_plan),
        ]
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            for label, bad_plan in fail_closed_plans:
                with self.subTest(fail_closed_case=label):
                    payload = json.dumps(bad_plan)
                    with self.assertRaises(ce.ConfigExtractError):
                        ce.extract_terraform(payload)
                    p_file = td_p / f"{label}.json"
                    p_file.write_text(payload, encoding="utf-8")
                    proc = run_xiryu("domain", "extract", "terraform", str(p_file))
                    self.assertEqual(proc.returncode, 2, f"{label}: {proc.stdout}\n{proc.stderr}")
                    self.assertNotIn("Traceback", proc.stderr)

        # GCP `INGRESS` allow firewall with `source_tags` or `source_service_accounts` (or `disabled: True` / `EGRESS`)
        for ok_label, fw_vals in (
            (
                "source_tags_only",
                {"direction": "INGRESS", "source_tags": ["app-tier"], "allow": [{"protocol": "tcp", "ports": ["5432"]}]},
            ),
            (
                "source_sa_only",
                {
                    "direction": "INGRESS",
                    "source_service_accounts": ["api@proj.iam.gserviceaccount.com"],
                    "allow": [{"protocol": "tcp", "ports": ["5432"]}],
                },
            ),
            (
                "disabled_no_source",
                {"direction": "INGRESS", "disabled": True, "allow": [{"protocol": "tcp", "ports": ["5432"]}]},
            ),
            (
                "egress_no_source",
                {"direction": "EGRESS", "allow": [{"protocol": "tcp", "ports": ["5432"]}]},
            ),
        ):
            with self.subTest(gcp_valid_fw=ok_label):
                ok_fw_plan = {
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "google_compute_firewall.fw_ok",
                                    "mode": "managed",
                                    "type": "google_compute_firewall",
                                    "name": "fw_ok",
                                    "values": fw_vals,
                                }
                            ]
                        }
                    }
                }
                out_fw_ok = ce.extract_terraform(json.dumps(ok_fw_plan))
                self.assertIn("assume not has_public_ingress", out_fw_ok)
                self.assertIn("assume not public_db_exposed", out_fw_ok)

        # `aws_memorydb_cluster` + CouchDB (5984) & CockroachDB (26257) ports in `_DB_PORTS`
        self.assertEqual(
            ce._DB_PORTS,
            frozenset({5432, 3306, 1433, 1521, 27017, 6379, 9042, 9200, 11211, 5984, 26257}),
        )
        for db_port in (5984, 26257):
            port_plan = {
                "planned_values": {
                    "root_module": {
                        "resources": [
                            {
                                "address": "aws_security_group.dbp",
                                "mode": "managed",
                                "type": "aws_security_group",
                                "name": "dbp",
                                "values": {
                                    "ingress": [
                                        {
                                            "from_port": db_port,
                                            "to_port": db_port,
                                            "protocol": "tcp",
                                            "cidr_blocks": ["0.0.0.0/0"],
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
            out_dbp = ce.extract_terraform(json.dumps(port_plan))
            self.assertIn("assume public_db_exposed", out_dbp)

        memdb_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.ma",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "ma",
                            "values": {
                                "id": "sg-ma",
                                "ingress": [{"from_port": 6379, "to_port": 6379, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/1"]}],
                            },
                        },
                        {
                            "address": "aws_security_group.mb",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "mb",
                            "values": {
                                "id": "sg-mb",
                                "ingress": [{"from_port": 6379, "to_port": 6379, "protocol": "tcp", "cidr_blocks": ["128.0.0.0/1"]}],
                            },
                        },
                        {
                            "address": "aws_memorydb_cluster.mem",
                            "mode": "managed",
                            "type": "aws_memorydb_cluster",
                            "name": "mem",
                            "values": {"security_group_ids": ["sg-ma", "sg-mb"]},
                        },
                    ]
                }
            }
        }
        out_memdb = ce.extract_terraform(json.dumps(memdb_plan))
        self.assertIn("assume public_db_exposed", out_memdb)
        self.assertIn("assume has_public_ingress", out_memdb)

    def test_zero_candidate_sg_nsg_fail_closed_az_assoc_cfgref_literal_precedence_and_trailslash(self):
        def _az_rule_vals(name: str, pfx: str, port: str = "22") -> dict:
            return {
                "name": name,
                "priority": 100,
                "direction": "Inbound",
                "access": "Allow",
                "protocol": "Tcp",
                "source_port_range": "*",
                "destination_port_range": port,
                "source_address_prefix": pfx,
                "destination_address_prefix": "*",
            }

        # 1. Major: 0-candidate standalone AWS SG / VPC SG rule or Azure NSG rule MUST fail closed (exit 2)
        #    even on `planned_values`-only plans without `resource_changes`.
        aws_rule_noplan_sgid_absent = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group_rule.r1",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "r1",
                            "values": {
                                "type": "ingress",
                                "from_port": 22,
                                "to_port": 22,
                                "protocol": "tcp",
                                "cidr_blocks": ["0.0.0.0/1"],
                            },
                        },
                        {
                            "address": "aws_security_group_rule.r2",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "r2",
                            "values": {
                                "type": "ingress",
                                "from_port": 22,
                                "to_port": 22,
                                "protocol": "tcp",
                                "cidr_blocks": ["128.0.0.0/1"],
                            },
                        },
                    ]
                }
            }
        }
        aws_vpc_rule_noplan_sgid_absent = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_vpc_security_group_ingress_rule.r1",
                            "mode": "managed",
                            "type": "aws_vpc_security_group_ingress_rule",
                            "name": "r1",
                            "values": {
                                "from_port": 22,
                                "to_port": 22,
                                "ip_protocol": "tcp",
                                "cidr_ipv4": "0.0.0.0/1",
                            },
                        }
                    ]
                }
            }
        }
        az_two_rules_rg_absent_noplan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_rule.r1",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r1",
                            "values": {
                                **_az_rule_vals("r1", "0.0.0.0/1"),
                                "network_security_group_name": "nsg",
                                "resource_group_name": "rg1",
                            },
                        },
                        {
                            "address": "azurerm_network_security_rule.r2",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r2",
                            "values": {
                                **_az_rule_vals("r2", "128.0.0.0/1"),
                                "network_security_group_name": "nsg",
                            },
                        },
                    ]
                }
            }
        }
        az_two_rules_name_absent_noplan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_rule.r1",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r1",
                            "values": {
                                **_az_rule_vals("r1", "0.0.0.0/1"),
                                "resource_group_name": "rg1",
                            },
                        },
                        {
                            "address": "azurerm_network_security_rule.r2",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r2",
                            "values": {
                                **_az_rule_vals("r2", "128.0.0.0/1"),
                                "resource_group_name": "rg1",
                            },
                        },
                    ]
                }
            }
        }
        az_assoc_unknown_two_nsgs = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_group.a",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "a",
                            "values": {"name": "nsg", "resource_group_name": "rg1", "security_rule": []},
                        },
                        {
                            "address": "azurerm_network_security_group.z",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "z",
                            "values": {"name": "nsg", "resource_group_name": "rg2", "security_rule": []},
                        },
                        {
                            "address": "azurerm_subnet.s",
                            "mode": "managed",
                            "type": "azurerm_subnet",
                            "name": "s",
                            "values": {"id": "sub-db", "name": "db"},
                        },
                        {
                            "address": "azurerm_subnet_network_security_group_association.x",
                            "mode": "managed",
                            "type": "azurerm_subnet_network_security_group_association",
                            "name": "x",
                            "values": {"subnet_id": "sub-db"},
                        },
                    ]
                }
            },
            "resource_changes": [
                {
                    "address": "azurerm_subnet_network_security_group_association.x",
                    "mode": "managed",
                    "type": "azurerm_subnet_network_security_group_association",
                    "name": "x",
                    "change": {
                        "actions": ["create"],
                        "after": {"subnet_id": "sub-db"},
                        "after_unknown": {"network_security_group_id": True},
                    },
                }
            ],
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_subnet_network_security_group_association.x",
                            "expressions": {
                                "network_security_group_id": {
                                    "references": [
                                        "azurerm_network_security_group.a.id",
                                        "azurerm_network_security_group.z.id",
                                    ]
                                }
                            },
                        }
                    ]
                }
            },
        }
        az_assoc_unknown_zero_nsgs = {
            "planned_values": az_assoc_unknown_two_nsgs["planned_values"],
            "resource_changes": az_assoc_unknown_two_nsgs["resource_changes"],
        }

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            for label, bad_plan in (
                ("aws_rule_noplan_sgid_absent", aws_rule_noplan_sgid_absent),
                ("aws_vpc_rule_noplan_sgid_absent", aws_vpc_rule_noplan_sgid_absent),
                ("az_two_rules_rg_absent_noplan", az_two_rules_rg_absent_noplan),
                ("az_two_rules_name_absent_noplan", az_two_rules_name_absent_noplan),
                ("az_assoc_unknown_two_nsgs", az_assoc_unknown_two_nsgs),
                ("az_assoc_unknown_zero_nsgs", az_assoc_unknown_zero_nsgs),
            ):
                with self.subTest(zero_or_multi_cand_fail_closed=label):
                    payload = json.dumps(bad_plan)
                    with self.assertRaises(ce.ConfigExtractError):
                        ce.extract_terraform(payload)
                    p_file = td_p / f"{label}.json"
                    p_file.write_text(payload, encoding="utf-8")
                    proc = run_xiryu("domain", "extract", "terraform", str(p_file))
                    self.assertEqual(proc.returncode, 2, f"{label}: {proc.stdout}\n{proc.stderr}")
                    self.assertNotIn("Traceback", proc.stderr)

        # When both `resource_group_name` and `network_security_group_name` ARE known non-empty strings
        # (even without an `azurerm_network_security_group` resource in the plan), case-insensitive
        # `(rg, nsg_name)` keying unions rules cleanly.
        az_two_rules_noplan_same = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_rule.r1",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r1",
                            "values": {
                                **_az_rule_vals("r1", "0.0.0.0/1"),
                                "network_security_group_name": "NSG",
                                "resource_group_name": "rg1",
                            },
                        },
                        {
                            "address": "azurerm_network_security_rule.r2",
                            "mode": "managed",
                            "type": "azurerm_network_security_rule",
                            "name": "r2",
                            "values": {
                                **_az_rule_vals("r2", "128.0.0.0/1"),
                                "network_security_group_name": "nsg",
                                "resource_group_name": "RG1",
                            },
                        },
                    ]
                }
            }
        }
        out_az_noplan_same = ce.extract_terraform(json.dumps(az_two_rules_noplan_same))
        self.assertIn("assume has_public_ingress", out_az_noplan_same)

        # 2. Minor: Known literal `security_group_id` (and `network_interface_id`) precedence over multi-ref
        #    `configuration` expressions, plus literal external SG ID grouping (`sg-ext`).
        aws_rule_literal_multi_cfg = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.a",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "a",
                            "values": {
                                "id": "sg-a",
                                "ingress": [
                                    {
                                        "from_port": 22,
                                        "to_port": 22,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["0.0.0.0/1"],
                                        "ipv6_cidr_blocks": [],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_security_group.b",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "b",
                            "values": {"id": "sg-b", "ingress": []},
                        },
                        {
                            "address": "aws_security_group_rule.r",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "r",
                            "values": {
                                "type": "ingress",
                                "security_group_id": "sg-a",
                                "from_port": 22,
                                "to_port": 22,
                                "protocol": "tcp",
                                "cidr_blocks": ["128.0.0.0/1"],
                            },
                        },
                    ]
                }
            },
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group_rule.r",
                            "expressions": {
                                "security_group_id": {
                                    "references": [
                                        "aws_security_group.a.id",
                                        "aws_security_group.a",
                                        "aws_security_group.b.id",
                                        "aws_security_group.b",
                                    ]
                                }
                            },
                        }
                    ]
                }
            },
        }
        out_lit_multi = ce.extract_terraform(json.dumps(aws_rule_literal_multi_cfg))
        self.assertIn("assume has_public_ingress", out_lit_multi)

        aws_rule_literal_ext_halves = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        aws_rule_literal_multi_cfg["planned_values"]["root_module"]["resources"][0],
                        {
                            "address": "aws_security_group_rule.ext1",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "ext1",
                            "values": {
                                "type": "ingress",
                                "security_group_id": "sg-ext",
                                "from_port": 22,
                                "to_port": 22,
                                "protocol": "tcp",
                                "cidr_blocks": ["0.0.0.0/1"],
                            },
                        },
                        {
                            "address": "aws_security_group_rule.ext2",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "ext2",
                            "values": {
                                "type": "ingress",
                                "security_group_id": "sg-ext",
                                "from_port": 22,
                                "to_port": 22,
                                "protocol": "tcp",
                                "cidr_blocks": ["128.0.0.0/1"],
                            },
                        },
                    ]
                }
            }
        }
        out_ext_halves = ce.extract_terraform(json.dumps(aws_rule_literal_ext_halves))
        self.assertIn("assume has_public_ingress", out_ext_halves)

        # 3. Minor: `az_assoc_noid_cfg` — `azurerm_subnet_network_security_group_association` and
        #    `azurerm_network_interface_security_group_association` with `after_unknown` IDs resolved via
        #    single `configuration` reference -> exit 0 + accurate DB/ingress exposure!
        sub_arm = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/virtualNetworks/v/subnets/db"
        az_assoc_noid_cfg = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_network_security_group.a",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "a",
                            "values": {
                                "name": "nsg",
                                "resource_group_name": "rg1",
                                "security_rule": [_az_rule_vals("i", "0.0.0.0/0", "22")],
                            },
                        },
                        {
                            "address": "azurerm_network_security_group.z",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "z",
                            "values": {
                                "name": "nsg",
                                "resource_group_name": "rg2",
                                "security_rule": [],
                            },
                        },
                        {
                            "address": "azurerm_subnet.s",
                            "mode": "managed",
                            "type": "azurerm_subnet",
                            "name": "s",
                            "values": {"name": "db"},
                        },
                        {
                            "address": "azurerm_subnet_network_security_group_association.x",
                            "mode": "managed",
                            "type": "azurerm_subnet_network_security_group_association",
                            "name": "x",
                            "values": {},
                        },
                        {
                            "address": "azurerm_network_interface.n",
                            "mode": "managed",
                            "type": "azurerm_network_interface",
                            "name": "n",
                            "values": {"name": "nic1"},
                        },
                        {
                            "address": "azurerm_network_interface_security_group_association.y",
                            "mode": "managed",
                            "type": "azurerm_network_interface_security_group_association",
                            "name": "y",
                            "values": {},
                        },
                        {
                            "address": "azurerm_postgresql_flexible_server.d",
                            "mode": "managed",
                            "type": "azurerm_postgresql_flexible_server",
                            "name": "d",
                            "values": {},
                        },
                    ]
                }
            },
            "resource_changes": [
                {
                    "address": "azurerm_subnet.s",
                    "mode": "managed",
                    "type": "azurerm_subnet",
                    "name": "s",
                    "change": {"actions": ["create"], "after": {"name": "db"}, "after_unknown": {"id": True}},
                },
                {
                    "address": "azurerm_subnet_network_security_group_association.x",
                    "mode": "managed",
                    "type": "azurerm_subnet_network_security_group_association",
                    "name": "x",
                    "change": {
                        "actions": ["create"],
                        "after": {},
                        "after_unknown": {"subnet_id": True, "network_security_group_id": True},
                    },
                },
                {
                    "address": "azurerm_network_interface.n",
                    "mode": "managed",
                    "type": "azurerm_network_interface",
                    "name": "n",
                    "change": {"actions": ["create"], "after": {"name": "nic1"}, "after_unknown": {"id": True}},
                },
                {
                    "address": "azurerm_network_interface_security_group_association.y",
                    "mode": "managed",
                    "type": "azurerm_network_interface_security_group_association",
                    "name": "y",
                    "change": {
                        "actions": ["create"],
                        "after": {},
                        "after_unknown": {"network_interface_id": True, "network_security_group_id": True},
                    },
                },
                {
                    "address": "azurerm_postgresql_flexible_server.d",
                    "mode": "managed",
                    "type": "azurerm_postgresql_flexible_server",
                    "name": "d",
                    "change": {"actions": ["create"], "after": {}, "after_unknown": {"delegated_subnet_id": True}},
                },
            ],
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_subnet_network_security_group_association.x",
                            "expressions": {
                                "subnet_id": {"references": ["azurerm_subnet.s.id", "azurerm_subnet.s"]},
                                "network_security_group_id": {
                                    "references": [
                                        "azurerm_network_security_group.a.id",
                                        "azurerm_network_security_group.a",
                                    ]
                                },
                            },
                        },
                        {
                            "address": "azurerm_network_interface_security_group_association.y",
                            "expressions": {
                                "network_interface_id": {
                                    "references": [
                                        "azurerm_network_interface.n.id",
                                        "azurerm_network_interface.n",
                                    ]
                                },
                                "network_security_group_id": {
                                    "references": [
                                        "azurerm_network_security_group.z.id",
                                        "azurerm_network_security_group.z",
                                    ]
                                },
                            },
                        },
                        {
                            "address": "azurerm_postgresql_flexible_server.d",
                            "expressions": {
                                "delegated_subnet_id": {"references": ["azurerm_subnet.s.id", "azurerm_subnet.s"]}
                            },
                        },
                    ]
                }
            },
        }
        with tempfile.TemporaryDirectory() as td:
            p_assoc = Path(td) / "az_assoc_noid_cfg.json"
            p_assoc.write_text(json.dumps(az_assoc_noid_cfg), encoding="utf-8")
            proc_assoc = run_xiryu("domain", "extract", "terraform", str(p_assoc))
            self.assertEqual(proc_assoc.returncode, 0, proc_assoc.stderr)
            self.assertIn("assume has_public_ingress", proc_assoc.stdout)
            self.assertIn("assume public_db_exposed", proc_assoc.stdout)

        # 4. Minor: Trailing `/` normalization on `subnet_id` / `delegated_subnet_id` / ARM IDs
        #    (both when `azurerm_subnet` is in the plan and when external/not in the plan).
        nsg_a_arm = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/networkSecurityGroups/nsg"
        base_az_nsgs = [
            {
                "address": "azurerm_network_security_group.a",
                "mode": "managed",
                "type": "azurerm_network_security_group",
                "name": "a",
                "values": {
                    "id": nsg_a_arm,
                    "name": "nsg",
                    "resource_group_name": "rg1",
                    "security_rule": [_az_rule_vals("i", "0.0.0.0/0", "22")],
                },
            },
            {
                "address": "azurerm_network_security_group.z",
                "mode": "managed",
                "type": "azurerm_network_security_group",
                "name": "z",
                "values": {
                    "id": "/subscriptions/s1/resourceGroups/rg2/providers/Microsoft.Network/networkSecurityGroups/nsg",
                    "name": "nsg",
                    "resource_group_name": "rg2",
                    "security_rule": [],
                },
            },
        ]
        for sub_in_plan in (True, False):
            with self.subTest(az_sub_trailslash_in_plan=sub_in_plan):
                resources = list(base_az_nsgs)
                if sub_in_plan:
                    resources.append(
                        {
                            "address": "azurerm_subnet.s",
                            "mode": "managed",
                            "type": "azurerm_subnet",
                            "name": "s",
                            "values": {"id": sub_arm, "name": "db"},
                        }
                    )
                resources.extend(
                    [
                        {
                            "address": "azurerm_subnet_network_security_group_association.x",
                            "mode": "managed",
                            "type": "azurerm_subnet_network_security_group_association",
                            "name": "x",
                            "values": {
                                "subnet_id": sub_arm + "/",
                                "network_security_group_id": nsg_a_arm + "/",
                            },
                        },
                        {
                            "address": "azurerm_postgresql_flexible_server.d",
                            "mode": "managed",
                            "type": "azurerm_postgresql_flexible_server",
                            "name": "d",
                            "values": {"delegated_subnet_id": sub_arm},
                        },
                    ]
                )
                out_trail = ce.extract_terraform(json.dumps({"planned_values": {"root_module": {"resources": resources}}}))
                self.assertIn("assume has_public_ingress", out_trail)
                self.assertIn("assume public_db_exposed", out_trail)

    def test_mixed_non_resource_cfg_refs_fail_closed_for_each_dot_keys_and_sg_id_case(self):
        def _az_rule_v(name: str, pfx: str, port: str = "22") -> dict:
            return {
                "name": name,
                "priority": 100,
                "direction": "Inbound",
                "access": "Allow",
                "protocol": "Tcp",
                "source_port_range": "*",
                "destination_port_range": port,
                "source_address_prefix": pfx,
                "destination_address_prefix": "*",
            }

        sub_db_id = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/virtualNetworks/v/subnets/db"
        sub_other_id = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/virtualNetworks/v/subnets/other"
        nic_id = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/networkInterfaces/nic1"
        nsg_a_id = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/networkSecurityGroups/nsga"

        az_nsgs_and_db = [
            {
                "address": "azurerm_network_security_group.a",
                "mode": "managed",
                "type": "azurerm_network_security_group",
                "name": "a",
                "values": {
                    "id": nsg_a_id,
                    "name": "nsga",
                    "resource_group_name": "rg1",
                    "security_rule": [_az_rule_v("i", "0.0.0.0/0", "22")],
                },
            },
            {
                "address": "azurerm_network_security_group.z",
                "mode": "managed",
                "type": "azurerm_network_security_group",
                "name": "z",
                "values": {
                    "name": "nsgz",
                    "resource_group_name": "rg1",
                    "security_rule": [],
                },
            },
            {
                "address": "azurerm_subnet.s",
                "mode": "managed",
                "type": "azurerm_subnet",
                "name": "s",
                "values": {"id": sub_db_id, "name": "db"},
            },
            {
                "address": "azurerm_subnet.o",
                "mode": "managed",
                "type": "azurerm_subnet",
                "name": "o",
                "values": {"id": sub_other_id, "name": "other"},
            },
            {
                "address": "azurerm_network_interface.n",
                "mode": "managed",
                "type": "azurerm_network_interface",
                "name": "n",
                "values": {"id": nic_id, "name": "nic1"},
            },
            {
                "address": "azurerm_postgresql_flexible_server.d",
                "mode": "managed",
                "type": "azurerm_postgresql_flexible_server",
                "name": "d",
                "values": {"delegated_subnet_id": sub_db_id},
            },
        ]
        z_refs = ["azurerm_network_security_group.z.id", "azurerm_network_security_group.z"]

        def _az_sub_assoc_plan(refs: list[str], *, with_rc: bool = True) -> dict:
            assoc_addr = "azurerm_subnet_network_security_group_association.x"
            plan: dict = {
                "planned_values": {
                    "root_module": {
                        "resources": [
                            *az_nsgs_and_db,
                            {
                                "address": assoc_addr,
                                "mode": "managed",
                                "type": "azurerm_subnet_network_security_group_association",
                                "name": "x",
                                "values": {"subnet_id": sub_db_id},
                            },
                        ]
                    }
                },
                "configuration": {
                    "root_module": {
                        "resources": [
                            {
                                "address": assoc_addr,
                                "expressions": {"network_security_group_id": {"references": refs}},
                            }
                        ]
                    }
                },
            }
            if with_rc:
                plan["resource_changes"] = [
                    {
                        "address": assoc_addr,
                        "mode": "managed",
                        "type": "azurerm_subnet_network_security_group_association",
                        "name": "x",
                        "change": {
                            "actions": ["create"],
                            "after": {"subnet_id": sub_db_id},
                            "after_unknown": {"network_security_group_id": True},
                        },
                    }
                ]
            return plan

        def _az_nic_assoc_plan(nsg_refs: list[str], nic_refs: list[str] | None = None) -> dict:
            assoc_addr = "azurerm_network_interface_security_group_association.y"
            vals = {} if nic_refs is not None else {"network_interface_id": nic_id}
            unk = (
                {"network_security_group_id": True, "network_interface_id": True}
                if nic_refs is not None
                else {"network_security_group_id": True}
            )
            exprs: dict = {"network_security_group_id": {"references": nsg_refs}}
            if nic_refs is not None:
                exprs["network_interface_id"] = {"references": nic_refs}
            return {
                "planned_values": {
                    "root_module": {
                        "resources": [
                            *az_nsgs_and_db,
                            {
                                "address": assoc_addr,
                                "mode": "managed",
                                "type": "azurerm_network_interface_security_group_association",
                                "name": "y",
                                "values": vals,
                            },
                        ]
                    }
                },
                "resource_changes": [
                    {
                        "address": assoc_addr,
                        "mode": "managed",
                        "type": "azurerm_network_interface_security_group_association",
                        "name": "y",
                        "change": {"actions": ["create"], "after": vals, "after_unknown": unk},
                    }
                ],
                "configuration": {"root_module": {"resources": [{"address": assoc_addr, "expressions": exprs}]}},
            }

        def _az_mod_assoc_plan(mod_refs: list[str], call_exprs: dict, extra_res: list[dict] = ()) -> dict:
            assoc_addr = "module.m.azurerm_subnet_network_security_group_association.x"
            return {
                "planned_values": {
                    "root_module": {
                        "resources": [
                            *az_nsgs_and_db,
                            *extra_res,
                            {
                                "address": assoc_addr,
                                "mode": "managed",
                                "type": "azurerm_subnet_network_security_group_association",
                                "name": "x",
                                "values": {"subnet_id": sub_db_id},
                            },
                        ]
                    }
                },
                "resource_changes": [
                    {
                        "address": assoc_addr,
                        "mode": "managed",
                        "type": "azurerm_subnet_network_security_group_association",
                        "name": "x",
                        "change": {
                            "actions": ["create"],
                            "after": {"subnet_id": sub_db_id},
                            "after_unknown": {"network_security_group_id": True},
                        },
                    }
                ],
                "configuration": {
                    "root_module": {
                        "module_calls": {
                            "m": {
                                "expressions": call_exprs,
                                "module": {
                                    "resources": [
                                        {
                                            "address": "azurerm_subnet_network_security_group_association.x",
                                            "expressions": {
                                                "network_security_group_id": {"references": mod_refs}
                                            },
                                        }
                                    ]
                                },
                            }
                        }
                    }
                },
            }

        az_sub_unk_mix_local = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        *az_nsgs_and_db,
                        {
                            "address": "azurerm_subnet_network_security_group_association.y",
                            "mode": "managed",
                            "type": "azurerm_subnet_network_security_group_association",
                            "name": "y",
                            "values": {"network_security_group_id": nsg_a_id},
                        },
                    ]
                }
            },
            "resource_changes": [
                {
                    "address": "azurerm_subnet_network_security_group_association.y",
                    "mode": "managed",
                    "type": "azurerm_subnet_network_security_group_association",
                    "name": "y",
                    "change": {
                        "actions": ["create"],
                        "after": {"network_security_group_id": nsg_a_id},
                        "after_unknown": {"subnet_id": True},
                    },
                }
            ],
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "azurerm_subnet_network_security_group_association.y",
                            "expressions": {
                                "subnet_id": {
                                    "references": ["local.sub", "azurerm_subnet.o.id", "azurerm_subnet.o"]
                                }
                            },
                        }
                    ]
                }
            },
        }

        aws_base_sgs = [
            {
                "address": "aws_security_group.a",
                "mode": "managed",
                "type": "aws_security_group",
                "name": "a",
                "values": {
                    "id": "sg-a",
                    "ingress": [
                        {"from_port": 5432, "to_port": 5432, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/1"]}
                    ],
                },
            },
            {
                "address": "aws_security_group.b",
                "mode": "managed",
                "type": "aws_security_group",
                "name": "b",
                "values": {
                    "id": "sg-b",
                    "ingress": [
                        {"from_port": 5432, "to_port": 5432, "protocol": "tcp", "cidr_blocks": ["128.0.0.0/1"]}
                    ],
                },
            },
            {
                "address": "aws_instance.box",
                "mode": "managed",
                "type": "aws_instance",
                "name": "box",
                "values": {},
            },
        ]

        def _aws_rule_mix_plan(refs: list[str], *, with_rc: bool = True) -> dict:
            rv = {
                "type": "ingress",
                "from_port": 22,
                "to_port": 22,
                "protocol": "tcp",
                "cidr_blocks": ["0.0.0.0/0"],
            }
            plan: dict = {
                "planned_values": {
                    "root_module": {
                        "resources": [
                            *aws_base_sgs,
                            {
                                "address": "aws_security_group_rule.r",
                                "mode": "managed",
                                "type": "aws_security_group_rule",
                                "name": "r",
                                "values": rv,
                            },
                        ]
                    }
                },
                "configuration": {
                    "root_module": {
                        "resources": [
                            {
                                "address": "aws_security_group_rule.r",
                                "expressions": {"security_group_id": {"references": refs}},
                            }
                        ]
                    }
                },
            }
            if with_rc:
                plan["resource_changes"] = [
                    {
                        "address": "aws_security_group_rule.r",
                        "mode": "managed",
                        "type": "aws_security_group_rule",
                        "name": "r",
                        "change": {"actions": ["create"], "after": rv, "after_unknown": {"security_group_id": True}},
                    }
                ]
            return plan

        def _aws_db_sg_list_plan(refs: list[str], *, unk_val: object = True) -> dict:
            plan: dict = {
                "planned_values": {
                    "root_module": {
                        "resources": [
                            *aws_base_sgs,
                            {
                                "address": "aws_db_instance.d",
                                "mode": "managed",
                                "type": "aws_db_instance",
                                "name": "d",
                                "values": {"publicly_accessible": False, "storage_encrypted": True},
                            },
                        ]
                    }
                },
                "configuration": {
                    "root_module": {
                        "resources": [
                            {
                                "address": "aws_db_instance.d",
                                "expressions": {"vpc_security_group_ids": {"references": refs}},
                            }
                        ]
                    }
                },
            }
            if unk_val is not None:
                plan["resource_changes"] = [
                    {
                        "address": "aws_db_instance.d",
                        "mode": "managed",
                        "type": "aws_db_instance",
                        "name": "d",
                        "change": {
                            "actions": ["create"],
                            "after": {"publicly_accessible": False, "storage_encrypted": True},
                            "after_unknown": {"vpc_security_group_ids": unk_val},
                        },
                    }
                ]
            return plan

        aws_vpc_mix_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {"address": "aws_vpc.v", "mode": "managed", "type": "aws_vpc", "name": "v", "values": {"id": "vpc-1"}},
                        {"address": "aws_subnet.s", "mode": "managed", "type": "aws_subnet", "name": "s", "values": {}},
                    ]
                }
            },
            "resource_changes": [
                {
                    "address": "aws_subnet.s",
                    "mode": "managed",
                    "type": "aws_subnet",
                    "name": "s",
                    "change": {"actions": ["create"], "after": {}, "after_unknown": {"vpc_id": True}},
                }
            ],
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_subnet.s",
                            "expressions": {"vpc_id": {"references": ["local.vpc", "aws_vpc.v.id", "aws_vpc.v"]}},
                        }
                    ]
                }
            },
        }

        gcp_net_mix_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_compute_network.n",
                            "mode": "managed",
                            "type": "google_compute_network",
                            "name": "n",
                            "values": {"name": "vpc1"},
                        },
                        {
                            "address": "google_compute_firewall.fw",
                            "mode": "managed",
                            "type": "google_compute_firewall",
                            "name": "fw",
                            "values": {
                                "direction": "INGRESS",
                                "source_ranges": ["10.0.0.0/8"],
                                "allow": [{"protocol": "tcp", "ports": ["443"]}],
                            },
                        },
                    ]
                }
            },
            "configuration": {
                "root_module": {
                    "resources": [
                        {
                            "address": "google_compute_firewall.fw",
                            "expressions": {
                                "network": {
                                    "references": [
                                        "local.net",
                                        "google_compute_network.n.self_link",
                                        "google_compute_network.n",
                                    ]
                                }
                            },
                        }
                    ]
                }
            },
        }

        cli_exit2_cases = [
            ("az_sub_mix_local", _az_sub_assoc_plan(["local.nsg_id", *z_refs])),
            ("az_sub_mix_data", _az_sub_assoc_plan(["data.azurerm_network_security_group.ext.id", *z_refs])),
            ("az_sub_mix_var", _az_sub_assoc_plan(["var.nsg_id", *z_refs])),
            ("az_sub_mix_mod_out", _az_sub_assoc_plan(["module.m.nsg_id", "module.m", *z_refs])),
            ("az_nic_mix_local", _az_nic_assoc_plan(["local.nsg_id", *z_refs])),
            ("aws_rule_mix_local", _aws_rule_mix_plan(["local.sg", "aws_security_group.a.id", "aws_security_group.a"])),
            ("aws_db_sg_mix_local", _aws_db_sg_list_plan(["local.sg", "aws_security_group.a.id", "aws_security_group.a"])),
        ]
        in_proc_only_cases = [
            ("az_sub_mix_local_no_rc", _az_sub_assoc_plan(["local.nsg_id", *z_refs], with_rc=False)),
            ("az_sub_mix_count_idx", _az_sub_assoc_plan(["count.index", *z_refs])),
            ("az_sub_mix_each_key", _az_sub_assoc_plan(["each.key", *z_refs])),
            ("az_sub_mix_non_nsg_res", _az_sub_assoc_plan(["azurerm_subnet.s.id", *z_refs])),
            (
                "az_nic_id_mix_local",
                _az_nic_assoc_plan(z_refs, ["local.nic_id", "azurerm_network_interface.n.id", "azurerm_network_interface.n"]),
            ),
            ("az_sub_id_mix_local", az_sub_unk_mix_local),
            (
                "az_mod_var_bound_mix",
                _az_mod_assoc_plan(["var.nsg_id"], {"nsg_id": {"references": ["local.n", *z_refs]}}),
            ),
            (
                "az_mod_var_plus_default",
                _az_mod_assoc_plan(
                    ["var.nsg_id", "azurerm_network_security_group.d.id", "azurerm_network_security_group.d"],
                    {"nsg_id": {"references": ["local.n"]}},
                    extra_res=[
                        {
                            "address": "module.m.azurerm_network_security_group.d",
                            "mode": "managed",
                            "type": "azurerm_network_security_group",
                            "name": "d",
                            "values": {"name": "dflt", "resource_group_name": "rg1", "security_rule": []},
                        }
                    ],
                ),
            ),
            ("aws_rule_mix_data", _aws_rule_mix_plan(["data.aws_security_group.ext.id", "aws_security_group.a.id"])),
            ("aws_rule_mix_var", _aws_rule_mix_plan(["var.sg_id", "aws_security_group.a.id"])),
            ("aws_rule_mix_mod_out", _aws_rule_mix_plan(["module.net.sg_id", "module.net", "aws_security_group.a.id"])),
            ("aws_rule_mix_non_sg", _aws_rule_mix_plan(["aws_instance.box.id", "aws_security_group.a.id"])),
            ("aws_rule_mix_local_no_rc", _aws_rule_mix_plan(["local.sg", "aws_security_group.a.id"], with_rc=False)),
            ("aws_db_sg_mix_data", _aws_db_sg_list_plan(["data.aws_security_group.ext.id", "aws_security_group.a.id"])),
            ("aws_db_sg_mix_var", _aws_db_sg_list_plan(["var.sg_id", "aws_security_group.a.id"])),
            ("aws_db_sg_mix_mod_out", _aws_db_sg_list_plan(["module.net.sg_id", "module.net", "aws_security_group.a.id"])),
            ("aws_db_sg_mix_non_sg", _aws_db_sg_list_plan(["aws_instance.box.id", "aws_security_group.a.id"])),
            ("aws_db_sg_mix_no_rc", _aws_db_sg_list_plan(["local.sg", "aws_security_group.a.id"], unk_val=None)),
            ("aws_vpc_mix_local", aws_vpc_mix_plan),
            ("gcp_net_mix_local", gcp_net_mix_plan),
        ]

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            for label, bad_plan in cli_exit2_cases:
                with self.subTest(mixed_ref_cli_exit2=label):
                    payload = json.dumps(bad_plan)
                    with self.assertRaises(ce.ConfigExtractError):
                        ce.extract_terraform(payload)
                    p_file = td_p / f"{label}.json"
                    p_file.write_text(payload, encoding="utf-8")
                    proc = run_xiryu("domain", "extract", "terraform", str(p_file))
                    self.assertEqual(proc.returncode, 2, f"{label}: {proc.stdout}\n{proc.stderr}")
                    self.assertNotIn("Traceback", proc.stderr)

        for label, bad_plan in in_proc_only_cases:
            with self.subTest(mixed_ref_fail_closed=label):
                with self.assertRaises(ce.ConfigExtractError):
                    ce.extract_terraform(json.dumps(bad_plan))

        # Clean bound module var (`mod_var_bound_a`) and clean multi-SG list (`[a, b]`, 0 non-SG refs) succeed!
        out_mod_bound_a = ce.extract_terraform(
            json.dumps(
                _az_mod_assoc_plan(
                    ["var.nsg_id"],
                    {
                        "nsg_id": {
                            "references": [
                                "azurerm_network_security_group.a.id",
                                "azurerm_network_security_group.a",
                            ]
                        }
                    },
                )
            )
        )
        self.assertIn("assume public_db_exposed", out_mod_bound_a)

        for unk_shape in (True, [True, True]):
            out_multi_sg = ce.extract_terraform(
                json.dumps(
                    _aws_db_sg_list_plan(
                        [
                            "aws_security_group.a.id",
                            "aws_security_group.a",
                            "aws_security_group.b.id",
                            "aws_security_group.b",
                        ],
                        unk_val=unk_shape,
                    )
                )
            )
            self.assertIn("assume has_public_ingress", out_multi_sg)
            self.assertIn("assume public_db_exposed", out_multi_sg)

        # `for_each` string keys containing dots (`x["a.b"]`) resolve cleanly without breaking on `.split(".")`!
        for target_key, expect_pub_db in (('x["a.b"]', True), ('x["c.d"]', False)):
            fe_dot_plan = {
                "planned_values": {
                    "root_module": {
                        "resources": [
                            {
                                "address": 'azurerm_network_security_group.x["a.b"]',
                                "mode": "managed",
                                "type": "azurerm_network_security_group",
                                "name": "x",
                                "index": "a.b",
                                "values": {
                                    "name": "na",
                                    "resource_group_name": "rg1",
                                    "security_rule": [_az_rule_v("i", "0.0.0.0/0", "22")],
                                },
                            },
                            {
                                "address": 'azurerm_network_security_group.x["c.d"]',
                                "mode": "managed",
                                "type": "azurerm_network_security_group",
                                "name": "x",
                                "index": "c.d",
                                "values": {"name": "nc", "resource_group_name": "rg1", "security_rule": []},
                            },
                            az_nsgs_and_db[2],
                            az_nsgs_and_db[5],
                            {
                                "address": "azurerm_subnet_network_security_group_association.x",
                                "mode": "managed",
                                "type": "azurerm_subnet_network_security_group_association",
                                "name": "x",
                                "values": {"subnet_id": sub_db_id},
                            },
                        ]
                    }
                },
                "resource_changes": [
                    {
                        "address": "azurerm_subnet_network_security_group_association.x",
                        "mode": "managed",
                        "type": "azurerm_subnet_network_security_group_association",
                        "name": "x",
                        "change": {
                            "actions": ["create"],
                            "after": {"subnet_id": sub_db_id},
                            "after_unknown": {"network_security_group_id": True},
                        },
                    }
                ],
                "configuration": {
                    "root_module": {
                        "resources": [
                            {
                                "address": "azurerm_subnet_network_security_group_association.x",
                                "expressions": {
                                    "network_security_group_id": {
                                        "references": [
                                            f"azurerm_network_security_group.{target_key}.id",
                                            f"azurerm_network_security_group.{target_key}",
                                        ]
                                    }
                                },
                            }
                        ]
                    }
                },
            }
            out_fe_dot = ce.extract_terraform(json.dumps(fe_dot_plan))
            if expect_pub_db:
                self.assertIn("assume public_db_exposed", out_fe_dot)
            else:
                self.assertIn("assume not public_db_exposed", out_fe_dot)

        # Case-insensitive AWS literal SG ID matching (`SG-0A1B` vs `sg-0a1b`) for managed & external SGs
        aws_case_sg_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.a",
                            "mode": "managed",
                            "type": "aws_security_group",
                            "name": "a",
                            "values": {
                                "id": "sg-0A1B",
                                "ingress": [
                                    {"from_port": 5432, "to_port": 5432, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/1"]}
                                ],
                            },
                        },
                        {
                            "address": "aws_security_group_rule.r_lower",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "r_lower",
                            "values": {
                                "type": "ingress",
                                "security_group_id": "sg-0a1b",
                                "from_port": 5432,
                                "to_port": 5432,
                                "protocol": "tcp",
                                "cidr_blocks": ["128.0.0.0/1"],
                            },
                        },
                        {
                            "address": "aws_db_instance.db",
                            "mode": "managed",
                            "type": "aws_db_instance",
                            "name": "db",
                            "values": {
                                "publicly_accessible": False,
                                "storage_encrypted": True,
                                "vpc_security_group_ids": ["SG-0a1b"],
                            },
                        },
                    ]
                }
            }
        }
        out_case_sg = ce.extract_terraform(json.dumps(aws_case_sg_plan))
        self.assertIn("assume has_public_ingress", out_case_sg)
        self.assertIn("assume public_db_exposed", out_case_sg)

        aws_ext_case_sg_plan = {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group_rule.e1",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "e1",
                            "values": {
                                "type": "ingress",
                                "security_group_id": "SG-EXT01",
                                "from_port": 22,
                                "to_port": 22,
                                "protocol": "tcp",
                                "cidr_blocks": ["0.0.0.0/1"],
                            },
                        },
                        {
                            "address": "aws_security_group_rule.e2",
                            "mode": "managed",
                            "type": "aws_security_group_rule",
                            "name": "e2",
                            "values": {
                                "type": "ingress",
                                "security_group_id": "sg-ext01",
                                "from_port": 22,
                                "to_port": 22,
                                "protocol": "tcp",
                                "cidr_blocks": ["128.0.0.0/1"],
                            },
                        },
                    ]
                }
            }
        }
        self.assertIn("assume has_public_ingress", ce.extract_terraform(json.dumps(aws_ext_case_sg_plan)))

    def test_config_extract_ast_hygiene_no_dead_internal_symbols(self):
        import ast

        src = (REPO / "xiryu-forge/config_extract.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        loaded = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name != "extract_config":
                    self.assertIn(node.name, loaded, f"dead top-level definition {node.name!r}")
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        self.assertIn(t.id, loaded, f"dead global {t.id!r}")
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                self.assertIn(node.target.id, loaded, f"dead annotated global {node.target.id!r}")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    sym = alias.asname or alias.name
                    if sym != "annotations":
                        self.assertIn(sym, loaded, f"unused import {sym!r}")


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
