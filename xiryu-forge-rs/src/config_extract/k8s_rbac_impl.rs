//! Volatile BoDD Phase B implementation for [`K8sRbacExtractor`] (Issue #404).
//!
//! Pure, zero-I/O extraction of multi-hop Kubernetes RBAC privilege escalation
//! facts from parsed YAML/JSON [`Val`] documents and deterministic
//! `config_policy`-compatible `.dsl` rendering.

use std::collections::{BTreeMap, BTreeSet, HashMap, VecDeque};

use super::k8s_rbac_spec::{
    EscalationKind, EscalationStep, K8sRbacExtractError, K8sRbacExtractOptions, K8sRbacExtractor,
    K8sRbacModel, SubjectKind, SubjectPrivilegeFacts, K8S_RBAC_KINDS, K8S_RBAC_LIST_KINDS,
    MAX_REPORTED_HOPS, UNREACHABLE_HOPS_SENTINEL,
};
use super::yaml::{map_get, Val};
use super::{dsl_ident, py_repr, sanitize_comment, validate_raw_name};

const RBAC_API_GROUP: &str = "rbac.authorization.k8s.io";
const MAX_LIST_DEPTH: usize = 64;
const DEFAULT_NAMESPACE: &str = "default";

pub struct DefaultK8sRbacExtractor;

#[derive(Debug, Clone)]
struct PolicyRule {
    api_groups: Vec<String>,
    resources: Vec<String>,
    resource_names: Vec<String>,
    verbs: Vec<String>,
}

#[derive(Debug, Clone)]
struct RoleDef {
    rules: Vec<PolicyRule>,
}

#[derive(Debug, Clone)]
struct SubjectRefKey {
    kind: SubjectKind,
    name: String,
    namespace: Option<String>,
}

impl SubjectRefKey {
    fn canonical_key(&self) -> String {
        match self.kind {
            SubjectKind::ServiceAccount => {
                let ns = self.namespace.as_deref().unwrap_or(DEFAULT_NAMESPACE);
                format!("sa:{ns}/{}", self.name)
            }
            SubjectKind::User => format!("user:{}", self.name),
            SubjectKind::Group => format!("group:{}", self.name),
        }
    }

    fn raw_ident(&self) -> String {
        match self.kind {
            SubjectKind::ServiceAccount => {
                let ns = self.namespace.as_deref().unwrap_or(DEFAULT_NAMESPACE);
                format!("sa_{ns}_{}", self.name)
            }
            SubjectKind::User => format!("user_{}", self.name),
            SubjectKind::Group => format!("group_{}", self.name),
        }
    }
}

#[derive(Debug, Clone)]
struct RoleBindingDef {
    namespace: Option<String>,
    role_ref_kind: String,
    role_ref_name: String,
    subjects: Vec<SubjectRefKey>,
}

struct ParsedSubject {
    key: SubjectRefKey,
    canonical_key: String,
    ident: String,
    is_direct_admin: bool,
    has_wildcard_privilege: bool,
    direct_secret_read: bool,
    cluster_secret_read: bool,
    has_impersonate: bool,
}

fn is_k8s_version_token(ver: &str) -> bool {
    let b = ver.as_bytes();
    if b.len() < 2 || b[0] != b'v' || !(b[1] >= b'1' && b[1] <= b'9') {
        return false;
    }
    let mut i = 2usize;
    while i < b.len() && b[i].is_ascii_digit() {
        i += 1;
    }
    if i == b.len() {
        return true;
    }
    let rest = &ver[i..];
    let after_pre = if let Some(r) = rest.strip_prefix("alpha") {
        r
    } else if let Some(r) = rest.strip_prefix("beta") {
        r
    } else {
        return false;
    };
    let ab = after_pre.as_bytes();
    !ab.is_empty() && (ab[0] >= b'1' && ab[0] <= b'9') && ab[1..].iter().all(|c| c.is_ascii_digit())
}

fn validate_api_version(kind: &str, api_version: Option<&str>) -> Result<(), K8sRbacExtractError> {
    let Some(ver) = api_version else {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "Kubernetes {} resource is missing 'apiVersion'",
            py_repr(kind)
        )));
    };
    match kind {
        "ServiceAccount" | "ServiceAccountList" => {
            if ver != "v1" {
                return Err(K8sRbacExtractError::InvalidSchema(format!(
                    "Kubernetes {} requires apiVersion 'v1', got {}",
                    py_repr(kind),
                    py_repr(ver)
                )));
            }
            Ok(())
        }
        "Role"
        | "ClusterRole"
        | "RoleBinding"
        | "ClusterRoleBinding"
        | "RoleList"
        | "ClusterRoleList"
        | "RoleBindingList"
        | "ClusterRoleBindingList" => {
            let prefix = format!("{RBAC_API_GROUP}/");
            let Some(vtok) = ver.strip_prefix(&prefix) else {
                return Err(K8sRbacExtractError::InvalidSchema(format!(
                    "Kubernetes {} requires apiVersion '{RBAC_API_GROUP}/<version>', got {}",
                    py_repr(kind),
                    py_repr(ver)
                )));
            };
            if !is_k8s_version_token(vtok) {
                return Err(K8sRbacExtractError::InvalidSchema(format!(
                    "Kubernetes {} has invalid RBAC apiVersion {}",
                    py_repr(kind),
                    py_repr(ver)
                )));
            }
            Ok(())
        }
        _ => Ok(()),
    }
}

fn flatten_docs<'a>(
    docs: &'a [Val],
    depth: usize,
    out: &mut Vec<&'a Val>,
) -> Result<(), K8sRbacExtractError> {
    if depth > MAX_LIST_DEPTH {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "Kubernetes List nesting exceeds maximum depth of {MAX_LIST_DEPTH}"
        )));
    }
    for doc in docs {
        if matches!(doc, Val::Null) {
            continue;
        }
        let Some(entries) = doc.as_map() else {
            return Err(K8sRbacExtractError::InvalidSchema(
                "Kubernetes manifest document must be a mapping/object".to_string(),
            ));
        };
        let Some(kind) = map_get(entries, "kind").and_then(Val::as_str) else {
            return Err(K8sRbacExtractError::InvalidSchema(
                "Kubernetes manifest document is missing string 'kind'".to_string(),
            ));
        };
        if kind.trim().is_empty() {
            return Err(K8sRbacExtractError::InvalidSchema(
                "Kubernetes manifest document has empty 'kind'".to_string(),
            ));
        }
        if K8S_RBAC_LIST_KINDS.contains(&kind) {
            if kind != "List" {
                let api_ver = map_get(entries, "apiVersion").and_then(Val::as_str);
                validate_api_version(kind, api_ver)?;
            }
            let Some(items) = map_get(entries, "items").and_then(Val::as_list) else {
                return Err(K8sRbacExtractError::InvalidSchema(format!(
                    "Kubernetes {} must have a list 'items' field",
                    py_repr(kind)
                )));
            };
            flatten_docs(items, depth + 1, out)?;
        } else {
            out.push(doc);
        }
    }
    Ok(())
}

fn extract_metadata(
    entries: &[(String, Val)],
    kind: &str,
    namespaced: bool,
) -> Result<(String, Option<String>), K8sRbacExtractError> {
    let Some(meta) = map_get(entries, "metadata").and_then(Val::as_map) else {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "Kubernetes {kind} is missing mapping 'metadata'"
        )));
    };
    let Some(name) = map_get(meta, "name").and_then(Val::as_str) else {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "Kubernetes {kind} is missing string 'metadata.name'"
        )));
    };
    if name.trim().is_empty() {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "Kubernetes {kind} has empty 'metadata.name'"
        )));
    }
    validate_raw_name(name, &format!("{kind} metadata.name"))
        .map_err(|e| K8sRbacExtractError::InvalidSchema(e.0))?;

    let namespace = if namespaced {
        match map_get(meta, "namespace") {
            None | Some(Val::Null) => Some(DEFAULT_NAMESPACE.to_string()),
            Some(Val::Str(ns)) => {
                if ns.trim().is_empty() {
                    Some(DEFAULT_NAMESPACE.to_string())
                } else {
                    validate_raw_name(ns, &format!("{kind} metadata.namespace"))
                        .map_err(|e| K8sRbacExtractError::InvalidSchema(e.0))?;
                    Some(ns.clone())
                }
            }
            Some(other) => {
                return Err(K8sRbacExtractError::InvalidSchema(format!(
                    "Kubernetes {kind} metadata.namespace must be a string, got {}",
                    other.py_type_name()
                )));
            }
        }
    } else {
        None
    };
    Ok((name.to_string(), namespace))
}

fn parse_string_list(
    entries: &[(String, Val)],
    field: &str,
    ctx: &str,
    required: bool,
) -> Result<Vec<String>, K8sRbacExtractError> {
    match map_get(entries, field) {
        None | Some(Val::Null) => {
            if required {
                Err(K8sRbacExtractError::InvalidSchema(format!(
                    "{ctx}: missing required list field {field}"
                )))
            } else {
                Ok(Vec::new())
            }
        }
        Some(Val::List(items)) => {
            let mut out = Vec::with_capacity(items.len());
            for item in items {
                let Some(s) = item.as_str() else {
                    return Err(K8sRbacExtractError::InvalidSchema(format!(
                        "{ctx}: {field} entries must be strings, got {}",
                        item.py_type_name()
                    )));
                };
                out.push(s.to_string());
            }
            Ok(out)
        }
        Some(other) => Err(K8sRbacExtractError::InvalidSchema(format!(
            "{ctx}: {field} must be a list of strings, got {}",
            other.py_type_name()
        ))),
    }
}

fn parse_rules(
    entries: &[(String, Val)],
    kind: &str,
    name: &str,
) -> Result<Vec<PolicyRule>, K8sRbacExtractError> {
    let ctx = format!("{kind} {}", py_repr(name));
    match map_get(entries, "rules") {
        None | Some(Val::Null) => Ok(Vec::new()),
        Some(Val::List(raw_rules)) => {
            let mut rules = Vec::with_capacity(raw_rules.len());
            for (idx, rv) in raw_rules.iter().enumerate() {
                let rctx = format!("{ctx} rules[{idx}]");
                let Some(rm) = rv.as_map() else {
                    return Err(K8sRbacExtractError::InvalidSchema(format!(
                        "{rctx}: rule must be a mapping/object"
                    )));
                };
                let api_groups = parse_string_list(rm, "apiGroups", &rctx, false)?;
                let resources = parse_string_list(rm, "resources", &rctx, false)?;
                let resource_names = parse_string_list(rm, "resourceNames", &rctx, false)?;
                let verbs = parse_string_list(rm, "verbs", &rctx, true)?;
                rules.push(PolicyRule {
                    api_groups,
                    resources,
                    resource_names,
                    verbs,
                });
            }
            Ok(rules)
        }
        Some(other) => Err(K8sRbacExtractError::InvalidSchema(format!(
            "{ctx}: 'rules' must be a list, got {}",
            other.py_type_name()
        ))),
    }
}

fn parse_binding(
    entries: &[(String, Val)],
    kind: &str,
    name: &str,
    binding_ns: Option<&str>,
) -> Result<RoleBindingDef, K8sRbacExtractError> {
    let ctx = format!("{kind} {}", py_repr(name));
    let Some(role_ref) = map_get(entries, "roleRef").and_then(Val::as_map) else {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "{ctx}: missing mapping 'roleRef'"
        )));
    };
    let Some(role_ref_kind) = map_get(role_ref, "kind").and_then(Val::as_str) else {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "{ctx}: roleRef is missing string 'kind'"
        )));
    };
    if role_ref_kind != "Role" && role_ref_kind != "ClusterRole" {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "{ctx}: roleRef.kind must be 'Role' or 'ClusterRole', got {}",
            py_repr(role_ref_kind)
        )));
    }
    if kind == "ClusterRoleBinding" && role_ref_kind != "ClusterRole" {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "{ctx}: ClusterRoleBinding roleRef.kind must be 'ClusterRole', got {}",
            py_repr(role_ref_kind)
        )));
    }
    let Some(role_ref_name) = map_get(role_ref, "name").and_then(Val::as_str) else {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "{ctx}: roleRef is missing string 'name'"
        )));
    };
    if role_ref_name.trim().is_empty() {
        return Err(K8sRbacExtractError::InvalidSchema(format!(
            "{ctx}: roleRef.name must not be empty"
        )));
    }
    if let Some(api_group_val) = map_get(role_ref, "apiGroup") {
        if !matches!(api_group_val, Val::Null) {
            let Some(ag) = api_group_val.as_str() else {
                return Err(K8sRbacExtractError::InvalidSchema(format!(
                    "{ctx}: roleRef.apiGroup must be a string"
                )));
            };
            if !ag.is_empty() && ag != RBAC_API_GROUP {
                return Err(K8sRbacExtractError::InvalidSchema(format!(
                    "{ctx}: roleRef.apiGroup must be '{RBAC_API_GROUP}', got {}",
                    py_repr(ag)
                )));
            }
        }
    }

    let subjects = match map_get(entries, "subjects") {
        None | Some(Val::Null) => Vec::new(),
        Some(Val::List(raw_subjs)) => {
            let mut out = Vec::with_capacity(raw_subjs.len());
            for (idx, sv) in raw_subjs.iter().enumerate() {
                let sctx = format!("{ctx} subjects[{idx}]");
                let Some(sm) = sv.as_map() else {
                    return Err(K8sRbacExtractError::InvalidSchema(format!(
                        "{sctx}: subject must be a mapping/object"
                    )));
                };
                let Some(sk) = map_get(sm, "kind").and_then(Val::as_str) else {
                    return Err(K8sRbacExtractError::InvalidSchema(format!(
                        "{sctx}: subject is missing string 'kind'"
                    )));
                };
                let subj_kind = match sk {
                    "ServiceAccount" => SubjectKind::ServiceAccount,
                    "User" => SubjectKind::User,
                    "Group" => SubjectKind::Group,
                    other => {
                        return Err(K8sRbacExtractError::InvalidSchema(format!(
                            "{sctx}: subject kind must be ServiceAccount, User, or Group, got {}",
                            py_repr(other)
                        )));
                    }
                };
                let Some(sn) = map_get(sm, "name").and_then(Val::as_str) else {
                    return Err(K8sRbacExtractError::InvalidSchema(format!(
                        "{sctx}: subject is missing string 'name'"
                    )));
                };
                if sn.trim().is_empty() {
                    return Err(K8sRbacExtractError::InvalidSchema(format!(
                        "{sctx}: subject name must not be empty"
                    )));
                }
                validate_raw_name(sn, &format!("{sctx} name"))
                    .map_err(|e| K8sRbacExtractError::InvalidSchema(e.0))?;

                let subj_ns = if subj_kind == SubjectKind::ServiceAccount {
                    match map_get(sm, "namespace") {
                        None | Some(Val::Null) => {
                            Some(binding_ns.unwrap_or(DEFAULT_NAMESPACE).to_string())
                        }
                        Some(Val::Str(ns)) => {
                            if ns.trim().is_empty() {
                                Some(binding_ns.unwrap_or(DEFAULT_NAMESPACE).to_string())
                            } else {
                                validate_raw_name(ns, &format!("{sctx} namespace"))
                                    .map_err(|e| K8sRbacExtractError::InvalidSchema(e.0))?;
                                Some(ns.clone())
                            }
                        }
                        Some(other) => {
                            return Err(K8sRbacExtractError::InvalidSchema(format!(
                                "{sctx}: subject namespace must be a string, got {}",
                                other.py_type_name()
                            )));
                        }
                    }
                } else {
                    None
                };

                out.push(SubjectRefKey {
                    kind: subj_kind,
                    name: sn.to_string(),
                    namespace: subj_ns,
                });
            }
            out
        }
        Some(other) => {
            return Err(K8sRbacExtractError::InvalidSchema(format!(
                "{ctx}: 'subjects' must be a list, got {}",
                other.py_type_name()
            )));
        }
    };

    Ok(RoleBindingDef {
        namespace: binding_ns.map(ToString::to_string),
        role_ref_kind: role_ref_kind.to_string(),
        role_ref_name: role_ref_name.to_string(),
        subjects,
    })
}

fn has_item(list: &[String], target: &str) -> bool {
    list.iter().any(|item| item == target)
}

fn api_group_matches(rule: &PolicyRule, group: &str) -> bool {
    rule.api_groups.iter().any(|g| g == "*" || g == group)
}

fn resource_matches(rule: &PolicyRule, resource: &str) -> bool {
    rule.resources.iter().any(|r| r == "*" || r == resource)
}

fn verb_matches(rule: &PolicyRule, verb: &str) -> bool {
    rule.verbs.iter().any(|v| v == "*" || v == verb)
}

fn resource_name_matches(rule: &PolicyRule, name: &str) -> bool {
    rule.resource_names.is_empty() || rule.resource_names.iter().any(|rn| rn == name)
}

fn via_rank(via: &EscalationKind) -> u8 {
    match via {
        EscalationKind::DirectClusterAdmin => 0,
        EscalationKind::WildcardPrivilege => 1,
        EscalationKind::BindOrEscalate => 2,
        EscalationKind::Impersonate => 3,
        EscalationKind::ServiceAccountToken => 4,
        EscalationKind::WorkloadPodSa => 5,
    }
}

fn via_label(via: &EscalationKind) -> &'static str {
    match via {
        EscalationKind::DirectClusterAdmin => "direct_cluster_admin",
        EscalationKind::WildcardPrivilege => "wildcard_privilege",
        EscalationKind::BindOrEscalate => "bind_or_escalate",
        EscalationKind::Impersonate => "impersonate",
        EscalationKind::ServiceAccountToken => "serviceaccount_token",
        EscalationKind::WorkloadPodSa => "workload_pod_sa",
    }
}

fn push_bool(lines: &mut Vec<String>, name: &str, value: bool) {
    lines.push(format!("var {name}"));
    if value {
        lines.push(format!("assume {name}"));
    } else {
        lines.push(format!("assume not {name}"));
    }
}

fn push_int(lines: &mut Vec<String>, name: &str, lo: i64, hi: i64, value: i64) {
    lines.push(format!("int {name} {lo}..{hi}"));
    lines.push(format!("assume {name} == {value}"));
}

fn register_subject(
    key: &SubjectRefKey,
    by_canonical: &mut BTreeMap<String, usize>,
    ident_to_canonical: &mut HashMap<String, String>,
    subjects: &mut Vec<ParsedSubject>,
) -> Result<usize, K8sRbacExtractError> {
    let canonical = key.canonical_key();
    if let Some(&idx) = by_canonical.get(&canonical) {
        return Ok(idx);
    }
    let raw_id = key.raw_ident();
    let ident = dsl_ident(&raw_id).map_err(|e| K8sRbacExtractError::InvalidSchema(e.0))?;
    if let Some(prev) = ident_to_canonical.get(&ident) {
        if prev != &canonical {
            return Err(K8sRbacExtractError::IdentCollision(format!(
                "RBAC subject {} collides with {} (both sanitize to DSL identifier {})",
                py_repr(&canonical),
                py_repr(prev),
                py_repr(&ident)
            )));
        }
    }
    ident_to_canonical.insert(ident.clone(), canonical.clone());
    let idx = subjects.len();
    by_canonical.insert(canonical.clone(), idx);
    subjects.push(ParsedSubject {
        key: key.clone(),
        canonical_key: canonical,
        ident,
        is_direct_admin: false,
        has_wildcard_privilege: false,
        direct_secret_read: false,
        cluster_secret_read: false,
        has_impersonate: false,
    });
    Ok(idx)
}

impl K8sRbacExtractor for DefaultK8sRbacExtractor {
    fn extract_model(
        &self,
        docs: &[Val],
        opts: &K8sRbacExtractOptions,
    ) -> Result<K8sRbacModel, K8sRbacExtractError> {
        let mut flat = Vec::new();
        flatten_docs(docs, 0, &mut flat)?;

        let mut declared_sas: BTreeSet<(String, String)> = BTreeSet::new();
        let mut roles: BTreeMap<(String, String), RoleDef> = BTreeMap::new();
        let mut cluster_roles: BTreeMap<String, RoleDef> = BTreeMap::new();
        let mut bindings: Vec<RoleBindingDef> = Vec::new();
        let mut unmodeled_kinds: BTreeMap<String, usize> = BTreeMap::new();
        let mut rbac_count = 0usize;

        for doc in flat {
            let Some(entries) = doc.as_map() else {
                continue;
            };
            let Some(kind) = map_get(entries, "kind").and_then(Val::as_str) else {
                continue;
            };
            if !K8S_RBAC_KINDS.contains(&kind) {
                if !opts.skip_unmodeled_kinds {
                    return Err(K8sRbacExtractError::UnsupportedKind(format!(
                        "unsupported Kubernetes RBAC kind: {}",
                        py_repr(kind)
                    )));
                }
                *unmodeled_kinds.entry(kind.to_string()).or_insert(0) += 1;
                continue;
            }
            let api_ver = map_get(entries, "apiVersion").and_then(Val::as_str);
            validate_api_version(kind, api_ver)?;
            rbac_count += 1;

            match kind {
                "ServiceAccount" => {
                    let (name, ns) = extract_metadata(entries, kind, true)?;
                    declared_sas.insert((ns.unwrap_or_else(|| DEFAULT_NAMESPACE.to_string()), name));
                }
                "Role" => {
                    let (name, ns) = extract_metadata(entries, kind, true)?;
                    let rules = parse_rules(entries, kind, &name)?;
                    roles.insert(
                        (ns.unwrap_or_else(|| DEFAULT_NAMESPACE.to_string()), name),
                        RoleDef { rules },
                    );
                }
                "ClusterRole" => {
                    let (name, _) = extract_metadata(entries, kind, false)?;
                    if let Some(agg) = map_get(entries, "aggregationRule") {
                        if !matches!(agg, Val::Null) {
                            return Err(K8sRbacExtractError::UnsupportedAggregationRule(format!(
                                "ClusterRole {} uses dynamic aggregationRule, which is not modeled (fail-closed)",
                                py_repr(&name)
                            )));
                        }
                    }
                    let rules = parse_rules(entries, kind, &name)?;
                    cluster_roles.insert(name, RoleDef { rules });
                }
                "RoleBinding" => {
                    let (name, ns) = extract_metadata(entries, kind, true)?;
                    let binding_ns = ns.unwrap_or_else(|| DEFAULT_NAMESPACE.to_string());
                    bindings.push(parse_binding(entries, kind, &name, Some(&binding_ns))?);
                }
                "ClusterRoleBinding" => {
                    let (name, _) = extract_metadata(entries, kind, false)?;
                    bindings.push(parse_binding(entries, kind, &name, None)?);
                }
                _ => {}
            }
        }

        if rbac_count == 0 {
            if opts.skip_unmodeled_kinds {
                return Ok(K8sRbacModel {
                    subjects: Vec::new(),
                    has_cluster_admin_escalation: false,
                    has_wildcard_privilege: false,
                    has_secret_read_escalation: false,
                    has_impersonate_privilege: false,
                    unmodeled_kinds,
                    empty_reason: Some(
                        "contains no modeled Kubernetes RBAC resources".to_string(),
                    ),
                    warnings: Vec::new(),
                });
            }
            return Err(K8sRbacExtractError::EmptyModel(
                "contains no modeled Kubernetes RBAC resources".to_string(),
            ));
        }

        let mut by_canonical: BTreeMap<String, usize> = BTreeMap::new();
        let mut ident_to_canonical: HashMap<String, String> = HashMap::new();
        let mut subjects: Vec<ParsedSubject> = Vec::new();

        for (ns, name) in &declared_sas {
            let key = SubjectRefKey {
                kind: SubjectKind::ServiceAccount,
                name: name.clone(),
                namespace: Some(ns.clone()),
            };
            register_subject(&key, &mut by_canonical, &mut ident_to_canonical, &mut subjects)?;
        }

        let mut binding_subject_indices: Vec<Vec<usize>> = Vec::with_capacity(bindings.len());
        for b in &bindings {
            let mut idxs = Vec::with_capacity(b.subjects.len());
            for s in &b.subjects {
                let idx =
                    register_subject(s, &mut by_canonical, &mut ident_to_canonical, &mut subjects)?;
                idxs.push(idx);
            }
            binding_subject_indices.push(idxs);
        }

        let n_subj = subjects.len();
        let admin_node = n_subj;
        let mut adj: Vec<Vec<(usize, EscalationKind)>> = vec![Vec::new(); n_subj];

        // Collect subjects that hold a RoleBinding/ClusterRoleBinding per namespace for
        // namespace-scoped bind/escalate edges.
        let mut ns_bound_subjects: BTreeMap<String, BTreeSet<usize>> = BTreeMap::new();
        for (b, subj_idxs) in bindings.iter().zip(binding_subject_indices.iter()) {
            if let Some(ref ns) = b.namespace {
                for &si in subj_idxs {
                    ns_bound_subjects.entry(ns.clone()).or_default().insert(si);
                }
            }
        }

        // Apply each binding's rules to its subjects and populate direct privileges & edges.
        let mut sa_indices_by_ns: BTreeMap<String, Vec<usize>> = BTreeMap::new();
        let mut all_sa_indices: Vec<usize> = Vec::new();
        let mut declared_sa_indices_by_ns: BTreeMap<String, Vec<usize>> = BTreeMap::new();
        let mut all_declared_sa_indices: Vec<usize> = Vec::new();
        let mut user_indices: Vec<usize> = Vec::new();
        let mut group_indices: Vec<usize> = Vec::new();

        for (idx, s) in subjects.iter().enumerate() {
            match s.key.kind {
                SubjectKind::ServiceAccount => {
                    let ns = s
                        .key
                        .namespace
                        .as_deref()
                        .unwrap_or(DEFAULT_NAMESPACE)
                        .to_string();
                    sa_indices_by_ns.entry(ns.clone()).or_default().push(idx);
                    all_sa_indices.push(idx);
                    if declared_sas.contains(&(ns.clone(), s.key.name.clone())) {
                        declared_sa_indices_by_ns
                            .entry(ns)
                            .or_default()
                            .push(idx);
                        all_declared_sa_indices.push(idx);
                    }
                }
                SubjectKind::User => user_indices.push(idx),
                SubjectKind::Group => group_indices.push(idx),
            }
        }

        for (b, subj_idxs) in bindings.iter().zip(binding_subject_indices.iter()) {
            let is_cluster_binding = b.namespace.is_none();
            if b.role_ref_kind == "ClusterRole" && b.role_ref_name == "cluster-admin" && is_cluster_binding {
                for &si in subj_idxs {
                    subjects[si].is_direct_admin = true;
                }
            }

            let rules_opt = if b.role_ref_kind == "ClusterRole" {
                cluster_roles.get(&b.role_ref_name).map(|r| r.rules.as_slice())
            } else if let Some(ref ns) = b.namespace {
                roles
                    .get(&(ns.clone(), b.role_ref_name.clone()))
                    .map(|r| r.rules.as_slice())
            } else {
                None
            };

            let Some(rules) = rules_opt else {
                continue;
            };

            for rule in rules {
                let api_star = has_item(&rule.api_groups, "*");
                let res_star = has_item(&rule.resources, "*");
                let verb_star = has_item(&rule.verbs, "*");
                let any_wildcard = api_star || res_star || verb_star;
                let full_wildcard = api_star && res_star && verb_star;

                let is_secret_read = api_group_matches(rule, "")
                    && resource_matches(rule, "secrets")
                    && (verb_matches(rule, "get")
                        || verb_matches(rule, "list")
                        || verb_matches(rule, "watch"));

                let is_impersonate = api_group_matches(rule, "")
                    && verb_matches(rule, "impersonate")
                    && (resource_matches(rule, "serviceaccounts")
                        || resource_matches(rule, "users")
                        || resource_matches(rule, "groups"));

                let is_cluster_bind_escalate = is_cluster_binding
                    && api_group_matches(rule, RBAC_API_GROUP)
                    && ((resource_matches(rule, "clusterroles")
                        && (verb_matches(rule, "bind") || verb_matches(rule, "escalate")))
                        || (resource_matches(rule, "clusterrolebindings")
                            && (verb_matches(rule, "create")
                                || verb_matches(rule, "patch")
                                || verb_matches(rule, "update"))));

                let is_ns_bind_escalate = !is_cluster_binding
                    && api_group_matches(rule, RBAC_API_GROUP)
                    && ((resource_matches(rule, "roles")
                        && (verb_matches(rule, "bind") || verb_matches(rule, "escalate")))
                        || (resource_matches(rule, "rolebindings")
                            && (verb_matches(rule, "create")
                                || verb_matches(rule, "patch")
                                || verb_matches(rule, "update"))));

                let is_pod_create = api_group_matches(rule, "")
                    && resource_matches(rule, "pods")
                    && verb_matches(rule, "create");

                let is_sa_token_create = api_group_matches(rule, "")
                    && resource_matches(rule, "serviceaccounts/token")
                    && verb_matches(rule, "create");

                for &si in subj_idxs {
                    if any_wildcard {
                        subjects[si].has_wildcard_privilege = true;
                    }
                    if is_cluster_binding && full_wildcard {
                        subjects[si].is_direct_admin = true;
                    }
                    if is_secret_read {
                        subjects[si].direct_secret_read = true;
                        if is_cluster_binding {
                            subjects[si].cluster_secret_read = true;
                        }
                    }
                    if is_impersonate {
                        subjects[si].has_impersonate = true;
                        if resource_matches(rule, "serviceaccounts") {
                            let candidates = match &b.namespace {
                                None => all_sa_indices.as_slice(),
                                Some(ns) => sa_indices_by_ns.get(ns).map_or(&[][..], Vec::as_slice),
                            };
                            for &ti in candidates {
                                if ti != si && resource_name_matches(rule, &subjects[ti].key.name) {
                                    adj[si].push((ti, EscalationKind::Impersonate));
                                }
                            }
                        }
                        if is_cluster_binding && resource_matches(rule, "users") {
                            for &ti in &user_indices {
                                if ti != si && resource_name_matches(rule, &subjects[ti].key.name) {
                                    adj[si].push((ti, EscalationKind::Impersonate));
                                }
                            }
                        }
                        if is_cluster_binding && resource_matches(rule, "groups") {
                            for &ti in &group_indices {
                                if ti != si && resource_name_matches(rule, &subjects[ti].key.name) {
                                    adj[si].push((ti, EscalationKind::Impersonate));
                                }
                            }
                        }
                    }
                    if is_cluster_bind_escalate {
                        adj[si].push((admin_node, EscalationKind::BindOrEscalate));
                    }
                    if is_ns_bind_escalate {
                        if let Some(ref ns) = b.namespace {
                            if let Some(targets) = ns_bound_subjects.get(ns) {
                                for &ti in targets {
                                    if ti != si {
                                        adj[si].push((ti, EscalationKind::BindOrEscalate));
                                    }
                                }
                            }
                        }
                    }
                    if is_pod_create {
                        let candidates = match &b.namespace {
                            None => all_declared_sa_indices.as_slice(),
                            Some(ns) => declared_sa_indices_by_ns
                                .get(ns)
                                .map_or(&[][..], Vec::as_slice),
                        };
                        for &ti in candidates {
                            if ti != si {
                                adj[si].push((ti, EscalationKind::WorkloadPodSa));
                            }
                        }
                    }
                    if is_sa_token_create {
                        let candidates = match &b.namespace {
                            None => all_sa_indices.as_slice(),
                            Some(ns) => sa_indices_by_ns.get(ns).map_or(&[][..], Vec::as_slice),
                        };
                        for &ti in candidates {
                            if ti != si && resource_name_matches(rule, &subjects[ti].key.name) {
                                adj[si].push((ti, EscalationKind::ServiceAccountToken));
                            }
                        }
                    }
                }
            }
        }

        // Deduplicate and deterministically sort adjacency lists.
        for edges in &mut adj {
            edges.sort_by(|(t1, v1), (t2, v2)| {
                let n1 = if *t1 == admin_node {
                    "cluster-admin"
                } else {
                    subjects[*t1].ident.as_str()
                };
                let n2 = if *t2 == admin_node {
                    "cluster-admin"
                } else {
                    subjects[*t2].ident.as_str()
                };
                n1.cmp(n2).then_with(|| via_rank(v1).cmp(&via_rank(v2)))
            });
            edges.dedup_by(|(t1, v1), (t2, v2)| t1 == t2 && via_rank(v1) == via_rank(v2));
        }

        let mut facts: Vec<SubjectPrivilegeFacts> = Vec::with_capacity(n_subj);
        let mut any_secret_read_escalation = false;

        for start in 0..n_subj {
            let s = &subjects[start];

            // Shortest-path BFS to admin node or direct admin subject.
            let (can_escalate, min_hops, path) = if s.is_direct_admin {
                (true, Some(0usize), Vec::new())
            } else {
                let mut queue: VecDeque<usize> = VecDeque::new();
                let mut visited: Vec<bool> = vec![false; n_subj + 1];
                let mut parent: Vec<Option<(usize, EscalationKind)>> = vec![None; n_subj + 1];
                let mut dist: Vec<usize> = vec![0; n_subj + 1];
                visited[start] = true;
                queue.push_back(start);
                let mut goal: Option<usize> = None;

                while let Some(cur) = queue.pop_front() {
                    if cur == admin_node {
                        goal = Some(cur);
                        break;
                    }
                    for (nxt, via) in &adj[cur] {
                        if !visited[*nxt] {
                            visited[*nxt] = true;
                            dist[*nxt] = dist[cur] + 1;
                            parent[*nxt] = Some((cur, via.clone()));
                            if *nxt == admin_node || subjects[*nxt].is_direct_admin {
                                goal = Some(*nxt);
                                break;
                            }
                            queue.push_back(*nxt);
                        }
                    }
                    if goal.is_some() {
                        break;
                    }
                }

                if let Some(g) = goal {
                    let mut steps = Vec::new();
                    let mut cur = g;
                    while let Some((prev, via)) = parent[cur].clone() {
                        let to_name = if cur == admin_node {
                            "cluster-admin".to_string()
                        } else {
                            subjects[cur].ident.clone()
                        };
                        steps.push(EscalationStep {
                            from: subjects[prev].ident.clone(),
                            via,
                            to: to_name,
                        });
                        cur = prev;
                    }
                    steps.reverse();
                    (true, Some(dist[g].min(MAX_REPORTED_HOPS)), steps)
                } else {
                    (false, None, Vec::new())
                }
            };

            // Transitive secret-read reachability along escalation edges.
            let mut has_secret_read = s.direct_secret_read;
            let mut secret_via_escalation = false;
            if !has_secret_read {
                let mut q: VecDeque<usize> = VecDeque::new();
                let mut seen: Vec<bool> = vec![false; n_subj];
                seen[start] = true;
                q.push_back(start);
                while let Some(cur) = q.pop_front() {
                    for (nxt, _) in &adj[cur] {
                        if *nxt == admin_node {
                            continue;
                        }
                        if !seen[*nxt] {
                            seen[*nxt] = true;
                            if subjects[*nxt].direct_secret_read {
                                has_secret_read = true;
                                secret_via_escalation = true;
                                break;
                            }
                            q.push_back(*nxt);
                        }
                    }
                    if has_secret_read {
                        break;
                    }
                }
            }

            if s.cluster_secret_read || (has_secret_read && (can_escalate || secret_via_escalation))
            {
                any_secret_read_escalation = true;
            }

            facts.push(SubjectPrivilegeFacts {
                ident: s.ident.clone(),
                canonical_key: s.canonical_key.clone(),
                is_direct_admin: s.is_direct_admin,
                can_escalate_to_admin: can_escalate,
                min_hops_to_admin: min_hops,
                escalation_path: path,
                has_wildcard_privilege: s.has_wildcard_privilege,
                has_secret_read,
                has_impersonate: s.has_impersonate,
            });
        }

        facts.sort_by(|a, b| a.ident.cmp(&b.ident));

        let has_cluster_admin_escalation = facts.iter().any(|s| s.can_escalate_to_admin);
        let has_wildcard_privilege = facts.iter().any(|s| s.has_wildcard_privilege);
        let has_impersonate_privilege = facts.iter().any(|s| s.has_impersonate);

        Ok(K8sRbacModel {
            subjects: facts,
            has_cluster_admin_escalation,
            has_wildcard_privilege,
            has_secret_read_escalation: any_secret_read_escalation,
            has_impersonate_privilege,
            unmodeled_kinds,
            empty_reason: None,
            warnings: Vec::new(),
        })
    }

    fn render_dsl(&self, model: &K8sRbacModel, source_label: &str) -> String {
        let mut lines = Vec::new();
        lines.push(sanitize_comment(&format!(
            "# Generated by xiryu domain extract k8s_rbac {source_label}"
        )));

        push_bool(
            &mut lines,
            "has_cluster_admin_escalation",
            model.has_cluster_admin_escalation,
        );
        push_bool(
            &mut lines,
            "has_wildcard_privilege",
            model.has_wildcard_privilege,
        );
        push_bool(
            &mut lines,
            "has_secret_read_escalation",
            model.has_secret_read_escalation,
        );
        push_bool(
            &mut lines,
            "has_impersonate_privilege",
            model.has_impersonate_privilege,
        );

        let hi = i64::try_from(UNREACHABLE_HOPS_SENTINEL).unwrap_or(8);
        for s in &model.subjects {
            let id = &s.ident;
            push_bool(
                &mut lines,
                &format!("subj_{id}_no_admin_escalation"),
                !s.can_escalate_to_admin,
            );
            push_bool(
                &mut lines,
                &format!("subj_{id}_direct_admin"),
                s.is_direct_admin,
            );
            push_bool(
                &mut lines,
                &format!("subj_{id}_has_wildcard"),
                s.has_wildcard_privilege,
            );
            push_bool(
                &mut lines,
                &format!("subj_{id}_has_secret_read"),
                s.has_secret_read,
            );
            push_bool(
                &mut lines,
                &format!("subj_{id}_has_impersonate"),
                s.has_impersonate,
            );
            let hops_val = s
                .min_hops_to_admin
                .and_then(|h| i64::try_from(h).ok())
                .unwrap_or(hi)
                .clamp(0, hi);
            push_int(
                &mut lines,
                &format!("subj_{id}_min_hops_to_admin"),
                0,
                hi,
                hops_val,
            );
            if s.can_escalate_to_admin {
                let desc = if s.escalation_path.is_empty() {
                    "direct cluster-admin (0 hops)".to_string()
                } else {
                    s.escalation_path
                        .iter()
                        .map(|step| format!("{} --[{}]--> {}", step.from, via_label(&step.via), step.to))
                        .collect::<Vec<_>>()
                        .join(" ; ")
                };
                lines.push(sanitize_comment(&format!(
                    "# escalation_path[{id}]: {desc}"
                )));
            }
        }

        let mut out = lines.join("\n");
        out.push('\n');
        out
    }
}
