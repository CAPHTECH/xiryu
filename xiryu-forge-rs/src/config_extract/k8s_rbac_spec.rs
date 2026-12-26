//! Persistent BoDD Phase A boundary for Kubernetes RBAC multi-hop privilege
//! escalation extraction (Issue #404).
//!
//! Zero I/O: accepts already-parsed YAML/JSON [`Val`] document lists and emits
//! pure IR models and `config_policy`-compatible `.dsl` facts.

use std::collections::BTreeMap;
use std::fmt;

use super::yaml::Val;

pub const K8S_RBAC_KINDS: &[&str] = &[
    "ServiceAccount",
    "Role",
    "ClusterRole",
    "RoleBinding",
    "ClusterRoleBinding",
];

pub const K8S_RBAC_LIST_KINDS: &[&str] = &[
    "List",
    "ServiceAccountList",
    "RoleList",
    "ClusterRoleList",
    "RoleBindingList",
    "ClusterRoleBindingList",
];

pub const MAX_REPORTED_HOPS: usize = 7;
pub const UNREACHABLE_HOPS_SENTINEL: usize = 8;

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum SubjectKind {
    ServiceAccount,
    User,
    Group,
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct SubjectRef {
    pub kind: SubjectKind,
    pub name: String,
    pub namespace: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EscalationKind {
    DirectClusterAdmin,
    WildcardPrivilege,
    Impersonate,
    BindOrEscalate,
    WorkloadPodSa,
    ServiceAccountToken,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EscalationStep {
    pub from: String,
    pub via: EscalationKind,
    pub to: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SubjectPrivilegeFacts {
    pub ident: String,
    pub canonical_key: String,
    pub is_direct_admin: bool,
    pub can_escalate_to_admin: bool,
    pub min_hops_to_admin: Option<usize>,
    pub escalation_path: Vec<EscalationStep>,
    pub has_wildcard_privilege: bool,
    pub has_secret_read: bool,
    pub has_impersonate: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct K8sRbacModel {
    pub subjects: Vec<SubjectPrivilegeFacts>,
    pub has_cluster_admin_escalation: bool,
    pub has_wildcard_privilege: bool,
    pub has_secret_read_escalation: bool,
    pub has_impersonate_privilege: bool,
    pub unmodeled_kinds: BTreeMap<String, usize>,
    pub empty_reason: Option<String>,
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct K8sRbacExtractOptions {
    pub skip_unmodeled_kinds: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum K8sRbacExtractError {
    UnsupportedKind(String),
    UnsupportedAggregationRule(String),
    InvalidSchema(String),
    IdentCollision(String),
    EmptyModel(String),
}

impl fmt::Display for K8sRbacExtractError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            K8sRbacExtractError::UnsupportedKind(m)
            | K8sRbacExtractError::UnsupportedAggregationRule(m)
            | K8sRbacExtractError::InvalidSchema(m)
            | K8sRbacExtractError::IdentCollision(m)
            | K8sRbacExtractError::EmptyModel(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for K8sRbacExtractError {}

/// Contract for extracting multi-hop RBAC privilege escalation facts from
/// parsed Kubernetes manifests (`[Q1]`–`[Q4]`).
pub trait K8sRbacExtractor {
    /// Build a validated [`K8sRbacModel`] from parsed Kubernetes documents.
    ///
    /// Postconditions:
    /// - `[Q2]` Recognizes `ServiceAccount` (`apiVersion: v1`), `Role`, `ClusterRole`,
    ///   `RoleBinding`, `ClusterRoleBinding` (`apiVersion: rbac.authorization.k8s.io/*`),
    ///   and `*List` wrappers.
    /// - `[Q2]` Rejects `ClusterRole.aggregationRule` with
    ///   [`K8sRbacExtractError::UnsupportedAggregationRule`].
    /// - `[Q2]` Rejects malformed `subjects`, `roleRef`, `rules`, or mismatched `apiVersion`
    ///   with [`K8sRbacExtractError::InvalidSchema`].
    /// - `[Q2]` Rejects non-RBAC kinds with [`K8sRbacExtractError::UnsupportedKind`] when
    ///   `!opts.skip_unmodeled_kinds`; when `opts.skip_unmodeled_kinds`, records skipped kinds
    ///   and counts in `unmodeled_kinds` and sets `empty_reason` if zero RBAC resources remain.
    /// - `[Q1]`/`[Q2]` Canonical subject identifiers:
    ///   `ServiceAccount` -> `dsl_ident("sa_<ns>_<name>")` (default namespace `"default"`),
    ///   `User` -> `dsl_ident("user_<name>")`, `Group` -> `dsl_ident("group_<name>")`.
    ///   Sorted lexicographically by `ident`; collisions fail with
    ///   [`K8sRbacExtractError::IdentCollision`].
    /// - `[Q2]` Escalation graph & multi-hop reachability (shortest BFS path to admin):
    ///   - Direct admin (`0` hops, `is_direct_admin = true`, `can_escalate_to_admin = true`):
    ///     bound via `ClusterRoleBinding` to `cluster-admin` OR to a `ClusterRole` granting
    ///     wildcard privilege (`apiGroups: ["*"]`, `resources: ["*"]`, `verbs: ["*"]`).
    ///   - Escalation edges (`1` hop per transition):
    ///     - `Impersonate`: verb `impersonate` (or `*`) on `serviceaccounts`/`users`/`groups`/`*`
    ///       (restricted to matching `resourceNames` if non-empty; cluster-wide if granted via
    ///       `ClusterRoleBinding`, namespace-scoped if granted via `RoleBinding`).
    ///     - `BindOrEscalate`: verb `bind`/`escalate`/`*` on `roles`/`clusterroles`/`*`, OR
    ///       verb `create`/`patch`/`update`/`*` on `rolebindings`/`clusterrolebindings`/`*`
    ///       (enabling grant of any role including `cluster-admin` when cluster-scoped, or
    ///       any role/SA reachable in that namespace when namespace-scoped; binding/escalating
    ///       `clusterroles`/`clusterrolebindings` reaches admin directly).
    ///     - `WorkloadPodSa`: verb `create`/`*` on `pods` in namespace `ns` reaches every
    ///       declared `ServiceAccount` in namespace `ns`.
    ///     - `ServiceAccountToken`: verb `create`/`*` on `serviceaccounts/token` in namespace
    ///       `ns` (or cluster-wide) reaches target `ServiceAccount`(s) in scope.
    /// - `[Q2]` Namespace isolation: namespaced `Role` + `RoleBinding` applies ONLY inside
    ///   `metadata.namespace` (default `"default"`). It cannot grant `cluster-admin` directly
    ///   or create pods targeting a `ServiceAccount` in another namespace.
    /// - `[Q2]` `has_secret_read`: true iff subject can read `secrets` (`get`/`list`/`watch`/`*`)
    ///   directly or via an escalating subject reachable from it (flagging `has_secret_read_escalation`
    ///   when a subject has `secret` read on top of cluster-wide or multi-hop access).
    fn extract_model(
        &self,
        docs: &[Val],
        opts: &K8sRbacExtractOptions,
    ) -> Result<K8sRbacModel, K8sRbacExtractError>;

    /// Render a deterministic `config_policy`-compatible `.dsl` snippet declaring:
    /// - Aggregate booleans (`var` + `assume [not ]...`): `has_cluster_admin_escalation`,
    ///   `has_wildcard_privilege`, `has_secret_read_escalation`, `has_impersonate_privilege`.
    /// - Per subject (sorted by `ident`):
    ///   - `var subj_<id>_no_admin_escalation` (`true` iff `!can_escalate_to_admin`)
    ///   - `var subj_<id>_direct_admin`
    ///   - `var subj_<id>_has_wildcard`
    ///   - `var subj_<id>_has_secret_read`
    ///   - `var subj_<id>_has_impersonate`
    ///   - `int subj_<id>_min_hops_to_admin 0..8` (`0` = direct admin, `1..=7` = hops,
    ///     `8` = [`UNREACHABLE_HOPS_SENTINEL`])
    /// - Comments `# escalation_path[<id>]: ...` for each subject with `can_escalate_to_admin`.
    /// Individual `var`/`int` declarations match `guard`'s variable scanner.
    fn render_dsl(&self, model: &K8sRbacModel, source_label: &str) -> String;
}

pub mod conformance {
    use std::collections::{BTreeMap, BTreeSet, VecDeque};

    use super::super::yaml::{parse_yaml_docs, Val};
    use super::{
        K8sRbacExtractError, K8sRbacExtractOptions, K8sRbacExtractor, MAX_REPORTED_HOPS,
        UNREACHABLE_HOPS_SENTINEL,
    };

    fn yaml_docs(src: &str) -> Vec<Val> {
        parse_yaml_docs(src).expect("valid yaml fixture")
    }

    fn opts_strict() -> K8sRbacExtractOptions {
        K8sRbacExtractOptions {
            skip_unmodeled_kinds: false,
        }
    }

    fn opts_skip() -> K8sRbacExtractOptions {
        K8sRbacExtractOptions {
            skip_unmodeled_kinds: true,
        }
    }

    /// Oracle: `[Q2]` least-privilege RBAC (read-only ConfigMap reader) has zero escalations
    /// and renders `var`/`int` facts with `UNREACHABLE_HOPS_SENTINEL`.
    pub fn contract_safe_least_privilege_rbac_passes_and_renders_dsl<E: K8sRbacExtractor>(
        extractor: &E,
    ) {
        let docs = yaml_docs(
            r#"
apiVersion: v1
kind: ServiceAccount
metadata:
  name: app-reader
  namespace: prod
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: config-reader
  namespace: prod
rules:
  - apiGroups: [""]
    resources: ["configmaps"]
    verbs: ["get", "list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: bind-config-reader
  namespace: prod
subjects:
  - kind: ServiceAccount
    name: app-reader
    namespace: prod
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: config-reader
"#,
        );
        let m = extractor
            .extract_model(&docs, &opts_strict())
            .expect("valid safe rbac");
        assert!(!m.has_cluster_admin_escalation);
        assert!(!m.has_wildcard_privilege);
        assert!(!m.has_secret_read_escalation);
        assert!(!m.has_impersonate_privilege);
        assert_eq!(m.subjects.len(), 1);
        let s = &m.subjects[0];
        assert_eq!(s.ident, "sa_prod_app_reader");
        assert!(!s.can_escalate_to_admin);
        assert_eq!(s.min_hops_to_admin, None);

        let dsl = extractor.render_dsl(&m, "safe.yaml");
        assert!(
            dsl.contains("var subj_sa_prod_app_reader_no_admin_escalation"),
            "dsl:\n{dsl}"
        );
        assert!(
            dsl.contains("assume subj_sa_prod_app_reader_no_admin_escalation"),
            "dsl:\n{dsl}"
        );
        assert!(
            dsl.contains(&format!(
                "int subj_sa_prod_app_reader_min_hops_to_admin 0..{UNREACHABLE_HOPS_SENTINEL}"
            )),
            "dsl:\n{dsl}"
        );
        assert!(
            dsl.contains(&format!(
                "assume subj_sa_prod_app_reader_min_hops_to_admin == {UNREACHABLE_HOPS_SENTINEL}"
            )),
            "dsl:\n{dsl}"
        );
    }

    /// Oracle: `[Q2]` direct `cluster-admin` binding and wildcard `*/*/*` ClusterRole are flagged
    /// as `0`-hop admin with `has_wildcard_privilege = true`.
    pub fn contract_detects_direct_cluster_admin_and_wildcard_privilege<E: K8sRbacExtractor>(
        extractor: &E,
    ) {
        let docs = yaml_docs(
            r#"
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: super-role
rules:
  - apiGroups: ["*"]
    resources: ["*"]
    verbs: ["*"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: bind-alice
subjects:
  - kind: User
    name: alice
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: super-role
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: bind-bob
subjects:
  - kind: User
    name: bob
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: cluster-admin
"#,
        );
        let m = extractor
            .extract_model(&docs, &opts_strict())
            .expect("valid rbac");
        assert!(m.has_cluster_admin_escalation);
        assert!(m.has_wildcard_privilege);
        let alice = m
            .subjects
            .iter()
            .find(|s| s.ident == "user_alice")
            .expect("alice");
        assert!(alice.is_direct_admin);
        assert!(alice.can_escalate_to_admin);
        assert!(alice.has_wildcard_privilege);
        assert_eq!(alice.min_hops_to_admin, Some(0));
        let bob = m
            .subjects
            .iter()
            .find(|s| s.ident == "user_bob")
            .expect("bob");
        assert!(bob.is_direct_admin);
        assert_eq!(bob.min_hops_to_admin, Some(0));
    }

    /// Oracle: `[Q2]` 2-hop chain `user:dev -> impersonate sa:ops/impersonator -> impersonate sa:kube-system/admin-sa (cluster-admin)`.
    pub fn contract_detects_two_hop_impersonate_escalation_chain<E: K8sRbacExtractor>(
        extractor: &E,
    ) {
        let docs = yaml_docs(
            r#"
apiVersion: v1
kind: ServiceAccount
metadata:
  name: helper-sa
  namespace: ops
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: admin-sa
  namespace: kube-system
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: imp-helper
rules:
  - apiGroups: [""]
    resources: ["serviceaccounts"]
    resourceNames: ["helper-sa"]
    verbs: ["impersonate"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: imp-admin
rules:
  - apiGroups: [""]
    resources: ["serviceaccounts"]
    resourceNames: ["admin-sa"]
    verbs: ["impersonate"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: dev-to-helper
subjects:
  - kind: User
    name: dev
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: imp-helper
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: helper-to-admin
subjects:
  - kind: ServiceAccount
    name: helper-sa
    namespace: ops
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: imp-admin
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: admin-bind
subjects:
  - kind: ServiceAccount
    name: admin-sa
    namespace: kube-system
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: cluster-admin
"#,
        );
        let m = extractor
            .extract_model(&docs, &opts_strict())
            .expect("valid rbac");
        assert!(m.has_cluster_admin_escalation);
        assert!(m.has_impersonate_privilege);
        let dev = m
            .subjects
            .iter()
            .find(|s| s.ident == "user_dev")
            .expect("dev");
        assert!(!dev.is_direct_admin);
        assert!(dev.can_escalate_to_admin);
        assert_eq!(dev.min_hops_to_admin, Some(2));
        assert_eq!(dev.escalation_path.len(), 2);

        let dsl = extractor.render_dsl(&m, "imp.yaml");
        assert!(
            dsl.contains("assume not subj_user_dev_no_admin_escalation"),
            "dsl:\n{dsl}"
        );
        assert!(dsl.contains("# escalation_path[user_dev]:"), "dsl:\n{dsl}");
    }

    /// Oracle: `[Q2]` 2-hop chain via same-namespace `pods` create -> SA with `clusterrolebindings` create -> cluster-admin.
    pub fn contract_detects_three_hop_pod_create_and_bind_escalation_chain<E: K8sRbacExtractor>(
        extractor: &E,
    ) {
        let docs = yaml_docs(
            r#"
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ci-runner
  namespace: ci
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: deployer
  namespace: ci
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: pod-creator
  namespace: ci
rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["create"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: ci-pod-creator
  namespace: ci
subjects:
  - kind: ServiceAccount
    name: ci-runner
    namespace: ci
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: pod-creator
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: crb-writer
rules:
  - apiGroups: ["rbac.authorization.k8s.io"]
    resources: ["clusterrolebindings"]
    verbs: ["create"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: deployer-crb
subjects:
  - kind: ServiceAccount
    name: deployer
    namespace: ci
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: crb-writer
"#,
        );
        let m = extractor
            .extract_model(&docs, &opts_strict())
            .expect("valid rbac");
        assert!(m.has_cluster_admin_escalation);
        let deployer = m
            .subjects
            .iter()
            .find(|s| s.ident == "sa_ci_deployer")
            .expect("deployer");
        assert!(deployer.can_escalate_to_admin);
        assert_eq!(deployer.min_hops_to_admin, Some(1));
        let ci = m
            .subjects
            .iter()
            .find(|s| s.ident == "sa_ci_ci_runner")
            .expect("ci-runner");
        assert!(ci.can_escalate_to_admin);
        assert_eq!(ci.min_hops_to_admin, Some(2));
    }

    /// Oracle: `[Q2]` detects `secrets` read (`get`/`list`/`watch`) and `serviceaccounts/token` escalation.
    pub fn contract_detects_secret_read_and_sa_token_escalation<E: K8sRbacExtractor>(
        extractor: &E,
    ) {
        let docs = yaml_docs(
            r#"
apiVersion: v1
kind: ServiceAccount
metadata:
  name: token-minter
  namespace: prod
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: secret-holder
  namespace: prod
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: mint-tokens
  namespace: prod
rules:
  - apiGroups: [""]
    resources: ["serviceaccounts/token"]
    verbs: ["create"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: bind-minter
  namespace: prod
subjects:
  - kind: ServiceAccount
    name: token-minter
    namespace: prod
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: mint-tokens
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: read-secrets
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    verbs: ["get", "list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: bind-secret-holder
subjects:
  - kind: ServiceAccount
    name: secret-holder
    namespace: prod
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: read-secrets
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: secret-holder-admin
subjects:
  - kind: ServiceAccount
    name: secret-holder
    namespace: prod
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: cluster-admin
"#,
        );
        let m = extractor
            .extract_model(&docs, &opts_strict())
            .expect("valid rbac");
        assert!(m.has_secret_read_escalation);
        assert!(m.has_cluster_admin_escalation);
        let minter = m
            .subjects
            .iter()
            .find(|s| s.ident == "sa_prod_token_minter")
            .expect("token-minter");
        assert!(minter.can_escalate_to_admin);
        assert_eq!(minter.min_hops_to_admin, Some(1));
        assert!(minter.has_secret_read);
    }

    /// Oracle: `[Q2]` namespaced `pods` create in `ns-a` cannot hijack an admin `ServiceAccount` in `ns-b`.
    pub fn contract_namespace_isolation_prevents_cross_namespace_pod_escalation<
        E: K8sRbacExtractor,
    >(
        extractor: &E,
    ) {
        let docs = yaml_docs(
            r#"
apiVersion: v1
kind: ServiceAccount
metadata:
  name: dev-sa
  namespace: team-a
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: admin-sa
  namespace: team-b
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: pod-creator
  namespace: team-a
rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["create"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: dev-pod-creator
  namespace: team-a
subjects:
  - kind: ServiceAccount
    name: dev-sa
    namespace: team-a
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: pod-creator
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: team-b-admin
subjects:
  - kind: ServiceAccount
    name: admin-sa
    namespace: team-b
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: cluster-admin
"#,
        );
        let m = extractor
            .extract_model(&docs, &opts_strict())
            .expect("valid rbac");
        let dev = m
            .subjects
            .iter()
            .find(|s| s.ident == "sa_team_a_dev_sa")
            .expect("dev-sa");
        assert!(!dev.can_escalate_to_admin);
        assert_eq!(dev.min_hops_to_admin, None);
    }

    /// Oracle: `[Q2]` dynamic `ClusterRole.aggregationRule` fails closed with `UnsupportedAggregationRule`.
    pub fn contract_rejects_aggregation_rule_fail_closed<E: K8sRbacExtractor>(extractor: &E) {
        let docs = yaml_docs(
            r#"
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: agg-role
aggregationRule:
  clusterRoleSelectors:
    - matchLabels:
        rbac.example.com/aggregate-to-admin: "true"
rules: []
"#,
        );
        assert!(matches!(
            extractor.extract_model(&docs, &opts_strict()),
            Err(K8sRbacExtractError::UnsupportedAggregationRule(_))
        ));
    }

    /// Oracle: `[Q2]` non-RBAC kinds fail closed by default (`UnsupportedKind`), and are skipped with
    /// explicit `unmodeled_kinds` disclosure when `skip_unmodeled_kinds = true`.
    pub fn contract_rejects_unmodeled_kind_by_default_and_skips_with_disclosure_when_opted_in<
        E: K8sRbacExtractor,
    >(
        extractor: &E,
    ) {
        let docs = yaml_docs(
            r#"
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
spec: {}
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: web-sa
  namespace: prod
"#,
        );
        assert!(matches!(
            extractor.extract_model(&docs, &opts_strict()),
            Err(K8sRbacExtractError::UnsupportedKind(_))
        ));
        let m = extractor
            .extract_model(&docs, &opts_skip())
            .expect("should skip Deployment when opted in");
        assert_eq!(m.unmodeled_kinds.get("Deployment"), Some(&1));
        assert!(m.empty_reason.is_none());

        let only_unmodeled = yaml_docs(
            r#"
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
spec: {}
"#,
        );
        let empty = extractor
            .extract_model(&only_unmodeled, &opts_skip())
            .expect("only unmodeled kinds yields empty_reason");
        assert!(empty.empty_reason.is_some());
        assert_eq!(empty.unmodeled_kinds.get("Deployment"), Some(&1));
    }

    /// Oracle: `[Q2]` bad `apiVersion`, missing `roleRef`, and sanitized subject identifier collisions fail closed.
    pub fn contract_rejects_malformed_schema_and_ident_collision<E: K8sRbacExtractor>(
        extractor: &E,
    ) {
        let bad_api = yaml_docs(
            r#"
apiVersion: evil.example/v1
kind: Role
metadata:
  name: spoof
rules: []
"#,
        );
        assert!(matches!(
            extractor.extract_model(&bad_api, &opts_strict()),
            Err(K8sRbacExtractError::InvalidSchema(_))
        ));

        let collision = yaml_docs(
            r#"
apiVersion: v1
kind: ServiceAccount
metadata:
  name: my-app
  namespace: prod
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: my_app
  namespace: prod
"#,
        );
        assert!(matches!(
            extractor.extract_model(&collision, &opts_strict()),
            Err(K8sRbacExtractError::IdentCollision(_))
        ));
    }

    /// Oracle: `[Q4]` independent explicit BFS reference oracle over a cyclic 4-node impersonation
    /// graph verifies `can_escalate_to_admin` and exact shortest-path `min_hops_to_admin`.
    pub fn contract_matches_independent_bfs_reference_oracle<E: K8sRbacExtractor>(extractor: &E) {
        let docs = yaml_docs(
            r#"
apiVersion: v1
kind: ServiceAccount
metadata:
  name: s0
  namespace: ns
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: s1
  namespace: ns
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: s2
  namespace: ns
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: s3
  namespace: ns
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: imp-s1
rules:
  - apiGroups: [""]
    resources: ["serviceaccounts"]
    resourceNames: ["s1"]
    verbs: ["impersonate"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: imp-s0
rules:
  - apiGroups: [""]
    resources: ["serviceaccounts"]
    resourceNames: ["s0"]
    verbs: ["impersonate"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: imp-s2
rules:
  - apiGroups: [""]
    resources: ["serviceaccounts"]
    resourceNames: ["s2"]
    verbs: ["impersonate"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: imp-s3
rules:
  - apiGroups: [""]
    resources: ["serviceaccounts"]
    resourceNames: ["s3"]
    verbs: ["impersonate"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: b01
subjects: [{ kind: ServiceAccount, name: s0, namespace: ns }]
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: imp-s1 }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: b10
subjects: [{ kind: ServiceAccount, name: s1, namespace: ns }]
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: imp-s0 }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: b12
subjects: [{ kind: ServiceAccount, name: s1, namespace: ns }]
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: imp-s2 }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: b23
subjects: [{ kind: ServiceAccount, name: s2, namespace: ns }]
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: imp-s3 }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: b3admin
subjects: [{ kind: ServiceAccount, name: s3, namespace: ns }]
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: cluster-admin }
"#,
        );
        // Independent BFS oracle on the graph: s0<->s1, s1->s2, s2->s3 (admin).
        let mut adj: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
        adj.insert("sa_ns_s0", vec!["sa_ns_s1"]);
        adj.insert("sa_ns_s1", vec!["sa_ns_s0", "sa_ns_s2"]);
        adj.insert("sa_ns_s2", vec!["sa_ns_s3"]);
        adj.insert("sa_ns_s3", vec![]);
        let admin_set: BTreeSet<&str> = ["sa_ns_s3"].into_iter().collect();

        let ref_dist = |start: &str| -> Option<usize> {
            let mut q = VecDeque::new();
            let mut seen = BTreeSet::new();
            q.push_back((start, 0usize));
            seen.insert(start);
            while let Some((cur, d)) = q.pop_front() {
                if admin_set.contains(cur) {
                    return Some(d.min(MAX_REPORTED_HOPS));
                }
                if let Some(nexts) = adj.get(cur) {
                    for &n in nexts {
                        if seen.insert(n) {
                            q.push_back((n, d + 1));
                        }
                    }
                }
            }
            None
        };

        let m = extractor
            .extract_model(&docs, &opts_strict())
            .expect("valid cyclic graph");
        for id in ["sa_ns_s0", "sa_ns_s1", "sa_ns_s2", "sa_ns_s3"] {
            let expected = ref_dist(id);
            let s = m.subjects.iter().find(|s| s.ident == id).expect("subject");
            assert_eq!(s.min_hops_to_admin, expected, "subject {id}");
            assert_eq!(s.can_escalate_to_admin, expected.is_some(), "subject {id}");
        }
    }
}
