//! Docker Compose and Kubernetes extractors.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use super::cidr::{
    exclude_cidr_list, nets_are_broad_public, nets_cover_all, parse_cidr, Ipv4Net, Ipv6Net,
};
use super::yaml::{is_valid_int_str, map_get, Val};
use super::{
    bool_assume, dsl_ident, int_assume, py_repr, register_ident, render_header, sanitize_comment,
    try_parse_json_or_yaml, validate_max_replicas, validate_raw_name, ConfigExtractError,
};

const LOOPBACK_HOSTS: &[&str] = &["127.0.0.1", "::1", "[::1]", "localhost"];

const K8S_WORKLOAD_KINDS: &[&str] = &["Deployment", "StatefulSet"];
pub const K8S_SUPPORTED_KINDS: &[&str] = &[
    "Deployment",
    "Ingress",
    "NetworkPolicy",
    "PodDisruptionBudget",
    "Service",
    "StatefulSet",
];
const K8S_LIST_KINDS: &[&str] = &[
    "List",
    "DeploymentList",
    "StatefulSetList",
    "ServiceList",
    "IngressList",
    "NetworkPolicyList",
    "PodDisruptionBudgetList",
];

// Order matches sorted(SAFE_IGNORABLE_K8S_KINDS) cleanly when needed.
pub const K8S_SAFE_IGNORABLE_KIND_API_GROUPS: &[(&str, &str)] = &[
    ("ClusterRole", "rbac.authorization.k8s.io"),
    ("ClusterRoleBinding", "rbac.authorization.k8s.io"),
    ("ConfigMap", ""),
    ("Lease", "coordination.k8s.io"),
    ("LimitRange", ""),
    ("Namespace", ""),
    ("PersistentVolume", ""),
    ("PersistentVolumeClaim", ""),
    ("PodMonitor", "monitoring.coreos.com"),
    ("PriorityClass", "scheduling.k8s.io"),
    ("PrometheusRule", "monitoring.coreos.com"),
    ("ResourceQuota", ""),
    ("Role", "rbac.authorization.k8s.io"),
    ("RoleBinding", "rbac.authorization.k8s.io"),
    ("RuntimeClass", "node.k8s.io"),
    ("Secret", ""),
    ("ServiceAccount", ""),
    ("ServiceMonitor", "monitoring.coreos.com"),
    ("StorageClass", "storage.k8s.io"),
    ("VolumeAttachment", "storage.k8s.io"),
];

pub fn safe_ignorable_api_group(kind: &str) -> Option<&'static str> {
    K8S_SAFE_IGNORABLE_KIND_API_GROUPS
        .iter()
        .find(|&&(k, _)| k == kind)
        .map(|&(_, g)| g)
}

fn is_k8s_supported_kind(kind: &str) -> bool {
    K8S_SUPPORTED_KINDS.contains(&kind)
}

fn is_k8s_list_kind(kind: &str) -> bool {
    K8S_LIST_KINDS.contains(&kind)
}

pub fn is_k8s_recognized_kind(kind: &str) -> bool {
    is_k8s_supported_kind(kind) || is_k8s_list_kind(kind)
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

// =========================================================================
// Docker Compose Extractor
// =========================================================================

fn compose_port_is_public(entry: &Val, svc_name: &str) -> Result<bool, ConfigExtractError> {
    match entry {
        Val::Int(_) => Ok(true),
        Val::Map(m) => {
            if let Some(Val::Str(host_ip)) = map_get(m, "host_ip") {
                if LOOPBACK_HOSTS.contains(&host_ip.trim().to_ascii_lowercase().as_str()) {
                    return Ok(false);
                }
            }
            Ok(map_get(m, "published").is_some() || map_get(m, "target").is_some())
        }
        Val::Str(raw_s) => {
            let s = raw_s.trim();
            if s.is_empty() {
                return Ok(false);
            }
            let base = s.split('/').next().unwrap_or(s);
            if base.starts_with("[::1]:")
                || base.starts_with("127.0.0.1:")
                || base.starts_with("localhost:")
            {
                return Ok(false);
            }
            Ok(true)
        }
        _ => Err(ConfigExtractError::new(format!(
            "Docker Compose service {} has invalid port entry {}",
            py_repr(svc_name),
            entry.py_repr()
        ))),
    }
}

fn compose_has_healthcheck(svc: &[(String, Val)]) -> bool {
    let Some(Val::Map(hc)) = map_get(svc, "healthcheck") else {
        return false;
    };
    if hc.is_empty() {
        return false;
    }
    if let Some(disable) = map_get(hc, "disable") {
        match disable {
            Val::Bool(true) => return false,
            Val::Int(1) => return false,
            Val::Str(s) if matches!(s.trim().to_ascii_lowercase().as_str(), "true" | "yes" | "1") => {
                return false
            }
            _ => {}
        }
    }
    match map_get(hc, "test") {
        Some(Val::Str(s)) => {
            let st = s.trim();
            !st.is_empty() && st != "NONE"
        }
        Some(Val::List(l)) => {
            if l.is_empty() {
                return false;
            }
            if let Some(Val::Str(first)) = l.first() {
                if first.trim() == "NONE" {
                    return false;
                }
            }
            true
        }
        _ => false,
    }
}

fn compose_replicas(
    svc: &[(String, Val)],
    svc_name: &str,
    max_replicas: i64,
) -> Result<i64, ConfigExtractError> {
    let mut rep_val: Option<&Val> = None;
    if let Some(Val::Map(deploy)) = map_get(svc, "deploy") {
        if let Some(v) = map_get(deploy, "replicas") {
            if !matches!(v, Val::Null) {
                rep_val = Some(v);
            }
        }
    }
    if rep_val.is_none() {
        if let Some(v) = map_get(svc, "scale") {
            if !matches!(v, Val::Null) {
                rep_val = Some(v);
            }
        }
    }

    let replicas: i64 = match rep_val {
        None => 1,
        Some(v) => match v.as_int_strict() {
            Some(n) if n >= 0 => match i64::try_from(n) {
                Ok(i) => i,
                Err(_) => {
                    return Err(ConfigExtractError::new(format!(
                        "Docker Compose service {} has replicas={} exceeding max_replicas={max_replicas}",
                        py_repr(svc_name),
                        n
                    )));
                }
            },
            _ => {
                return Err(ConfigExtractError::new(format!(
                    "Docker Compose service {} has invalid replicas {}",
                    py_repr(svc_name),
                    v.py_repr()
                )));
            }
        },
    };
    if replicas > max_replicas {
        return Err(ConfigExtractError::new(format!(
            "Docker Compose service {} has replicas={replicas} exceeding max_replicas={max_replicas}",
            py_repr(svc_name)
        )));
    }
    Ok(replicas)
}

fn compose_depends_on(svc: &[(String, Val)], svc_name: &str) -> Result<Vec<String>, ConfigExtractError> {
    let Some(deps) = map_get(svc, "depends_on") else {
        return Ok(Vec::new());
    };
    match deps {
        Val::Null => Ok(Vec::new()),
        Val::List(items) => {
            let mut out = Vec::with_capacity(items.len());
            for item in items {
                match item.as_str() {
                    Some(s) if !s.trim().is_empty() => out.push(s.trim().to_string()),
                    _ => {
                        return Err(ConfigExtractError::new(format!(
                            "Docker Compose service {} has invalid depends_on item {}",
                            py_repr(svc_name),
                            item.py_repr()
                        )));
                    }
                }
            }
            Ok(out)
        }
        Val::Map(entries) => {
            let mut out = Vec::with_capacity(entries.len());
            for (k, _) in entries {
                if k.trim().is_empty() {
                    return Err(ConfigExtractError::new(format!(
                        "Docker Compose service {} has invalid depends_on key {}",
                        py_repr(svc_name),
                        py_repr(k)
                    )));
                }
                out.push(k.trim().to_string());
            }
            Ok(out)
        }
        _ => Err(ConfigExtractError::new(format!(
            "Docker Compose service {} depends_on must be a list or mapping",
            py_repr(svc_name)
        ))),
    }
}

pub fn extract_compose(
    text: &str,
    max_replicas: i64,
    emit_pools: bool,
) -> Result<String, ConfigExtractError> {
    validate_max_replicas(max_replicas)?;
    let docs: Vec<Val> = try_parse_json_or_yaml(text)?
        .into_iter()
        .filter(|d| !matches!(d, Val::Null))
        .collect();
    if docs.len() != 1 {
        return Err(ConfigExtractError::new(
            "Docker Compose config must be a single mapping document",
        ));
    }
    let Some(root_map) = docs[0].as_map() else {
        return Err(ConfigExtractError::new(
            "Docker Compose config must be a single mapping document",
        ));
    };
    if map_get(root_map, "include").is_some() {
        return Err(ConfigExtractError::new(
            "Docker Compose config uses unsupported top-level `include` key",
        ));
    }
    let Some(Val::Map(services)) = map_get(root_map, "services") else {
        return Err(ConfigExtractError::new(
            "Docker Compose config must define a non-empty `services:` mapping",
        ));
    };
    if services.is_empty() {
        return Err(ConfigExtractError::new(
            "Docker Compose config must define a non-empty `services:` mapping",
        ));
    }

    for (raw_key, _) in services {
        if raw_key.is_empty() {
            return Err(ConfigExtractError::new(format!(
                "Docker Compose service name must be a non-empty string, got {}",
                py_repr(raw_key)
            )));
        }
        validate_raw_name(raw_key, "Docker Compose service name")?;
    }

    let mut sorted_services: Vec<(&str, &Val)> =
        services.iter().map(|(k, v)| (k.as_str(), v)).collect();
    sorted_services.sort_by(|a, b| {
        let da = dsl_ident(a.0).unwrap_or_default();
        let db = dsl_ident(b.0).unwrap_or_default();
        (da, a.0).cmp(&(db, b.0))
    });

    let mut used_idents: HashMap<String, String> = HashMap::new();
    let mut svc_idents: HashMap<&str, String> = HashMap::new();
    for &(raw_name, _) in &sorted_services {
        let ident = register_ident(raw_name, &mut used_idents, "Docker Compose service")?;
        svc_idents.insert(raw_name, ident);
    }

    let mut used_dsl_vars: HashSet<String> = HashSet::new();
    let mut lines = render_header("compose", max_replicas);
    let mut any_public = false;
    let mut pool_rows: Vec<(bool, bool, bool, i64)> = Vec::new();
    let mut svc_lines: Vec<String> = Vec::new();

    for (raw_name, svc_raw) in sorted_services {
        let svc_cfg: &[(String, Val)] = match svc_raw {
            Val::Null => &[],
            Val::Map(m) => m.as_slice(),
            _ => {
                return Err(ConfigExtractError::new(format!(
                    "Docker Compose service {} must be a mapping",
                    py_repr(raw_name)
                )));
            }
        };
        if map_get(svc_cfg, "extends").is_some() {
            return Err(ConfigExtractError::new(format!(
                "Docker Compose service {} uses unsupported `extends` key",
                py_repr(raw_name)
            )));
        }
        let s = &svc_idents[raw_name];
        let replicas = compose_replicas(svc_cfg, raw_name, max_replicas)?;

        let is_host_net = match map_get(svc_cfg, "network_mode") {
            None | Some(Val::Null) => false,
            Some(Val::Str(nm)) => nm.trim().eq_ignore_ascii_case("host"),
            Some(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Docker Compose service {} `network_mode` must be a string",
                    py_repr(raw_name)
                )));
            }
        };

        let ports: &[Val] = match map_get(svc_cfg, "ports") {
            None => &[],
            Some(v) if !v.is_truthy() => &[],
            Some(Val::List(l)) => l.as_slice(),
            Some(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Docker Compose service {} `ports` must be a list",
                    py_repr(raw_name)
                )));
            }
        };
        let mut is_public = is_host_net;
        if !is_public {
            for p in ports {
                if compose_port_is_public(p, raw_name)? {
                    is_public = true;
                    break;
                }
            }
        }
        if is_public {
            any_public = true;
        }

        let has_hc = compose_has_healthcheck(svc_cfg);
        let restart_always = matches!(map_get(svc_cfg, "restart"), Some(Val::Str(r)) if r == "always");

        svc_lines.push(format!("# service: {}", sanitize_comment(raw_name)));
        svc_lines.extend(bool_assume(&format!("svc_{s}_present"), true, Some(&mut used_dsl_vars))?);
        svc_lines.extend(int_assume(
            &format!("cfg_{s}_replicas"),
            0,
            max_replicas,
            replicas,
            Some(&mut used_dsl_vars),
        )?);
        svc_lines.extend(bool_assume(&format!("svc_{s}_public"), is_public, Some(&mut used_dsl_vars))?);
        svc_lines.extend(bool_assume(
            &format!("svc_{s}_healthcheck"),
            has_hc,
            Some(&mut used_dsl_vars),
        )?);
        svc_lines.extend(bool_assume(
            &format!("svc_{s}_restart_always"),
            restart_always,
            Some(&mut used_dsl_vars),
        )?);

        let deps = compose_depends_on(svc_cfg, raw_name)?;
        let mut dep_used: HashMap<String, String> = HashMap::new();
        let mut seen_raw_deps: HashSet<String> = HashSet::new();
        for d in deps {
            validate_raw_name(&d, "Docker Compose dependency")?;
            if !svc_idents.contains_key(d.as_str()) {
                return Err(ConfigExtractError::new(format!(
                    "Docker Compose service {} depends_on unknown service {}",
                    py_repr(raw_name),
                    py_repr(&d)
                )));
            }
            if !seen_raw_deps.insert(d.clone()) {
                continue;
            }
            register_ident(&d, &mut dep_used, "Docker Compose dependency")?;
        }
        let mut dep_idents: Vec<String> = dep_used.into_keys().collect();
        dep_idents.sort();
        for d_ident in dep_idents {
            svc_lines.extend(bool_assume(
                &format!("svc_{s}_depends_on_{d_ident}"),
                true,
                Some(&mut used_dsl_vars),
            )?);
        }

        pool_rows.push((is_public, has_hc, restart_always, replicas));
    }

    lines.extend(bool_assume("has_public_port", any_public, Some(&mut used_dsl_vars))?);
    lines.extend(svc_lines);

    if emit_pools && !pool_rows.is_empty() {
        lines.push(format!("pool services {} {{", pool_rows.len()));
        lines.push("  present: bool".to_string());
        lines.push("  public: bool".to_string());
        lines.push("  healthcheck: bool".to_string());
        lines.push("  restart_always: bool".to_string());
        lines.push(format!("  replicas: int 0..{max_replicas}"));
        lines.push("}".to_string());
        for (idx, (is_pub, has_hc, rst_always, rep)) in pool_rows.iter().enumerate() {
            let pub_e = if *is_pub {
                format!("services[{idx}].public")
            } else {
                format!("not services[{idx}].public")
            };
            let hc_e = if *has_hc {
                format!("services[{idx}].healthcheck")
            } else {
                format!("not services[{idx}].healthcheck")
            };
            let rst_e = if *rst_always {
                format!("services[{idx}].restart_always")
            } else {
                format!("not services[{idx}].restart_always")
            };
            lines.push(format!(
                "assume services[{idx}].present and {pub_e} and {hc_e} and {rst_e} and services[{idx}].replicas == {rep}"
            ));
        }
    }

    let mut out = lines.join("\n");
    out.push('\n');
    Ok(out)
}

// =========================================================================
// Kubernetes Extractor
// =========================================================================

fn flatten_k8s_docs(docs: &[Val]) -> Result<Vec<Vec<(String, Val)>>, ConfigExtractError> {
    let mut out = Vec::new();
    for doc in docs {
        if matches!(doc, Val::Null) {
            continue;
        }
        let Some(m) = doc.as_map() else {
            return Err(ConfigExtractError::new(format!(
                "Kubernetes manifest must be a mapping, got {}",
                doc.py_type_name()
            )));
        };
        let Some(Val::Str(kind)) = map_get(m, "kind") else {
            return Err(ConfigExtractError::new(
                "Kubernetes manifest is missing required `kind` field",
            ));
        };
        if kind.is_empty() {
            return Err(ConfigExtractError::new(
                "Kubernetes manifest is missing required `kind` field",
            ));
        }
        if is_k8s_list_kind(kind) {
            match map_get(m, "items") {
                None | Some(Val::Null) => continue,
                Some(Val::List(items)) => {
                    out.extend(flatten_k8s_docs(items)?);
                }
                Some(_) => {
                    return Err(ConfigExtractError::new(format!(
                        "Kubernetes {kind} `items` must be a list"
                    )));
                }
            }
        } else {
            out.push(m.to_vec());
        }
    }
    Ok(out)
}

fn parse_k8s_int_or_pct_raw(val: &Val, field_name: &str) -> Result<(i128, bool), ConfigExtractError> {
    if let Some(n) = val.as_int_strict() {
        if n < 0 {
            return Err(ConfigExtractError::new(format!(
                "Kubernetes {field_name} cannot be negative ({n})"
            )));
        }
        return Ok((n, false));
    }
    if let Some(s) = val.as_str() {
        let trimmed = s.trim();
        if let Some(pct_str) = trimmed.strip_suffix('%') {
            if !is_valid_int_str(pct_str) {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes {field_name} has invalid percentage {}",
                    val.py_repr()
                )));
            }
            let pct = pct_str.parse::<i128>().unwrap_or(-1);
            if !(0..=100).contains(&pct) {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes {field_name} percentage out of range: {}",
                    val.py_repr()
                )));
            }
            return Ok((pct, true));
        }
    }
    Err(ConfigExtractError::new(format!(
        "Kubernetes {field_name} must be an integer or percentage string, got {}",
        val.py_repr()
    )))
}

fn ceil_pct_of(total: i64, pct: i128) -> i64 {
    if total <= 0 || pct <= 0 {
        return 0;
    }
    let prod = (total as i128) * pct;
    i64::try_from((prod + 99) / 100).unwrap_or(i64::MAX)
}

fn floor_pct_of(total: i64, pct: i128) -> i64 {
    if total <= 0 || pct <= 0 {
        return 0;
    }
    let prod = (total as i128) * pct;
    i64::try_from(prod / 100).unwrap_or(i64::MAX)
}

fn parse_k8s_int_or_pct(
    val: &Val,
    total: i64,
    round_up: bool,
    field_name: &str,
    max_replicas: i64,
) -> Result<i64, ConfigExtractError> {
    let (parsed, is_pct) = parse_k8s_int_or_pct_raw(val, field_name)?;
    let computed: i64 = if !is_pct {
        match i64::try_from(parsed) {
            Ok(v) => v,
            Err(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes {field_name}={parsed} exceeds max_replicas={max_replicas}"
                )));
            }
        }
    } else if round_up {
        ceil_pct_of(total, parsed)
    } else {
        floor_pct_of(total, parsed)
    };
    if computed > max_replicas {
        return Err(ConfigExtractError::new(format!(
            "Kubernetes {field_name}={computed} exceeds max_replicas={max_replicas}"
        )));
    }
    Ok(computed)
}

fn labels_match(selector_labels: &[(String, Val)], target_labels: &[(String, Val)]) -> bool {
    if selector_labels.is_empty() {
        return false;
    }
    selector_labels
        .iter()
        .all(|(k, v)| map_get(target_labels, k).is_some_and(|tv| tv == v))
}

fn is_empty_k8s_selector(sel: Option<&Val>) -> bool {
    match sel {
        None | Some(Val::Null) => true,
        Some(Val::Map(m)) => {
            if m.is_empty() {
                return true;
            }
            let ml_empty = !map_get(m, "matchLabels").is_some_and(Val::is_truthy);
            let me_empty = !map_get(m, "matchExpressions").is_some_and(Val::is_truthy);
            ml_empty && me_empty
        }
        _ => false,
    }
}

fn is_default_deny_ingress(spec: &[(String, Val)]) -> bool {
    let pod_sel_val = match map_get(spec, "podSelector") {
        None | Some(Val::Null) => None,
        Some(v @ Val::Map(_)) => Some(v),
        Some(_) => return false,
    };
    if !is_empty_k8s_selector(pod_sel_val) {
        return false;
    }
    let policy_types = map_get(spec, "policyTypes");
    let ingress_rules = map_get(spec, "ingress");
    let has_ingress_type = matches!(
        policy_types,
        Some(Val::List(pts)) if pts.iter().any(|x| matches!(x, Val::Str(s) if s == "Ingress"))
    );
    let ingress_empty_or_none = match ingress_rules {
        None | Some(Val::Null) => true,
        Some(Val::List(l)) => l.is_empty(),
        _ => false,
    };
    if has_ingress_type && ingress_empty_or_none {
        return true;
    }
    if matches!(policy_types, None | Some(Val::Null))
        && matches!(ingress_rules, Some(Val::List(l)) if l.is_empty())
    {
        return true;
    }
    false
}

fn analyze_namespace_netpols(
    ns_specs: &[&[(String, Val)]],
) -> Result<(bool, bool, bool, bool), ConfigExtractError> {
    let has_deny = ns_specs.iter().any(|s| is_default_deny_ingress(s));
    let mut has_allow_all = false;
    let mut v4_nets: Vec<Ipv4Net> = Vec::new();
    let mut v6_nets: Vec<Ipv6Net> = Vec::new();

    for &spec in ns_specs {
        let policy_types = map_get(spec, "policyTypes");
        let ingress_rules = map_get(spec, "ingress");
        if matches!(policy_types, Some(Val::List(pts)) if !pts.iter().any(|x| matches!(x, Val::Str(s) if s == "Ingress")))
            && matches!(ingress_rules, None | Some(Val::Null))
        {
            continue;
        }
        let rules_list = match ingress_rules {
            None | Some(Val::Null) => continue,
            Some(Val::List(l)) if l.is_empty() => continue,
            Some(Val::List(l)) => l,
            Some(_) => {
                return Err(ConfigExtractError::new(
                    "Kubernetes NetworkPolicy `ingress` must be a list",
                ));
            }
        };
        for rule_val in rules_list {
            let Some(rule) = rule_val.as_map() else {
                return Err(ConfigExtractError::new(
                    "Kubernetes NetworkPolicy `ingress` entries must be mappings",
                ));
            };
            let from_list = match map_get(rule, "from") {
                None | Some(Val::Null) => {
                    has_allow_all = true;
                    continue;
                }
                Some(Val::List(l)) if l.is_empty() => {
                    has_allow_all = true;
                    continue;
                }
                Some(Val::List(l)) => l,
                Some(_) => {
                    return Err(ConfigExtractError::new(
                        "Kubernetes NetworkPolicy `ingress[].from` must be a list",
                    ));
                }
            };
            for peer_val in from_list {
                let Some(peer) = peer_val.as_map() else {
                    return Err(ConfigExtractError::new(
                        "Kubernetes NetworkPolicy `ingress[].from[]` must be a mapping",
                    ));
                };
                if peer.is_empty() {
                    has_allow_all = true;
                    continue;
                }
                let ns_sel = map_get(peer, "namespaceSelector").filter(|v| !matches!(v, Val::Null));
                let pod_sel = map_get(peer, "podSelector").filter(|v| !matches!(v, Val::Null));
                let ipb_val = map_get(peer, "ipBlock").filter(|v| !matches!(v, Val::Null));
                if let Some(v) = ns_sel {
                    if v.as_map().is_none() {
                        return Err(ConfigExtractError::new(
                            "Kubernetes NetworkPolicy `namespaceSelector` must be a mapping",
                        ));
                    }
                }
                if let Some(v) = pod_sel {
                    if v.as_map().is_none() {
                        return Err(ConfigExtractError::new(
                            "Kubernetes NetworkPolicy `podSelector` must be a mapping",
                        ));
                    }
                }
                if let Some(v) = ipb_val {
                    if v.as_map().is_none() {
                        return Err(ConfigExtractError::new(
                            "Kubernetes NetworkPolicy `ipBlock` must be a mapping",
                        ));
                    }
                }
                if let Some(Val::Map(ipb)) = ipb_val {
                    let exc_list: &[Val] = match map_get(ipb, "except") {
                        None | Some(Val::Null) => &[],
                        Some(Val::List(l)) => l.as_slice(),
                        Some(_) => {
                            return Err(ConfigExtractError::new(
                                "Kubernetes NetworkPolicy `ipBlock.except` must be a list",
                            ));
                        }
                    };
                    let Some(Val::Str(cidr)) = map_get(ipb, "cidr") else {
                        return Err(ConfigExtractError::new(
                            "Kubernetes NetworkPolicy `ipBlock.cidr` must be a non-empty CIDR string",
                        ));
                    };
                    let cidr_t = cidr.trim();
                    if cidr_t.is_empty() {
                        return Err(ConfigExtractError::new(
                            "Kubernetes NetworkPolicy `ipBlock.cidr` must be a non-empty CIDR string",
                        ));
                    }
                    let base_net = parse_cidr(cidr_t, "Kubernetes NetworkPolicy ipBlock.cidr")?;
                    let (rem_v4, rem_v6) = exclude_cidr_list(base_net, exc_list)?;
                    v4_nets.extend(rem_v4);
                    v6_nets.extend(rem_v6);
                } else {
                    match (ns_sel, pod_sel) {
                        (None, None) => has_allow_all = true,
                        (Some(_), None) => {
                            if is_empty_k8s_selector(ns_sel) {
                                has_allow_all = true;
                            }
                        }
                        (None, Some(_)) => {
                            if is_empty_k8s_selector(pod_sel) {
                                has_allow_all = true;
                            }
                        }
                        (Some(_), Some(_)) => {
                            if is_empty_k8s_selector(ns_sel) && is_empty_k8s_selector(pod_sel) {
                                has_allow_all = true;
                            }
                        }
                    }
                }
            }
        }
    }

    let ipblock_covers_all = nets_cover_all(&v4_nets, &v6_nets);
    let ipblock_covers_broad = ipblock_covers_all || nets_are_broad_public(&v4_nets, &v6_nets);
    if ipblock_covers_all {
        has_allow_all = true;
    }
    Ok((has_deny, has_allow_all, ipblock_covers_all, ipblock_covers_broad))
}

fn k8s_ingress_is_public(spec: &[(String, Val)]) -> Result<bool, ConfigExtractError> {
    match map_get(spec, "rules") {
        None | Some(Val::Null) => {}
        Some(Val::List(l)) => {
            if !l.is_empty() {
                return Ok(true);
            }
        }
        Some(_) => {
            return Err(ConfigExtractError::new(
                "Kubernetes Ingress `spec.rules` must be a list",
            ));
        }
    }
    for key in ["defaultBackend", "backend"] {
        match map_get(spec, key) {
            None | Some(Val::Null) => {}
            Some(Val::Map(m)) => {
                if !m.is_empty() {
                    return Ok(true);
                }
            }
            Some(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes Ingress `spec.{key}` must be a mapping"
                )));
            }
        }
    }
    Ok(false)
}

fn k8s_pod_spec_has_host_exposure(
    pod_spec: Option<&Val>,
    kind: &str,
    name: &str,
) -> Result<bool, ConfigExtractError> {
    let pod_map = match pod_spec {
        None | Some(Val::Null) => return Ok(false),
        Some(Val::Map(m)) => m,
        Some(_) => {
            return Err(ConfigExtractError::new(format!(
                "Kubernetes {kind} {} `template.spec` must be a mapping",
                py_repr(name)
            )));
        }
    };
    if matches!(map_get(pod_map, "hostNetwork"), Some(Val::Bool(true))) {
        return Ok(true);
    }
    for c_key in ["containers", "initContainers", "ephemeralContainers"] {
        let c_list = match map_get(pod_map, c_key) {
            None | Some(Val::Null) => continue,
            Some(Val::List(l)) => l,
            Some(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes {kind} {} `{c_key}` must be a list",
                    py_repr(name)
                )));
            }
        };
        for c_val in c_list {
            let Some(c) = c_val.as_map() else {
                continue;
            };
            let ports = match map_get(c, "ports") {
                None | Some(Val::Null) => continue,
                Some(Val::List(l)) => l,
                Some(_) => {
                    return Err(ConfigExtractError::new(format!(
                        "Kubernetes {kind} {} container `ports` must be a list",
                        py_repr(name)
                    )));
                }
            };
            for p_val in ports {
                let Some(p) = p_val.as_map() else {
                    continue;
                };
                if let Some(hp) = map_get(p, "hostPort") {
                    if let Some(n) = hp.as_int_strict() {
                        if n > 0 {
                            return Ok(true);
                        }
                    } else if let Some(s) = hp.as_str() {
                        let st = s.trim();
                        if !st.is_empty() && st != "0" {
                            return Ok(true);
                        }
                    }
                }
            }
        }
    }
    Ok(false)
}

fn k8s_pdb_is_effective(
    spec: &[(String, Val)],
    replicas: i64,
    pdb_name: &str,
) -> Result<bool, ConfigExtractError> {
    let raw_min = map_get(spec, "minAvailable").filter(|v| !matches!(v, Val::Null));
    let raw_max = map_get(spec, "maxUnavailable").filter(|v| !matches!(v, Val::Null));
    if raw_min.is_some() && raw_max.is_some() {
        return Err(ConfigExtractError::new(format!(
            "Kubernetes PodDisruptionBudget {} cannot specify both `minAvailable` and `maxUnavailable`",
            py_repr(pdb_name)
        )));
    }
    if let Some(rv) = raw_min {
        let (val, is_pct) = parse_k8s_int_or_pct_raw(
            rv,
            &format!("PodDisruptionBudget {} minAvailable", py_repr(pdb_name)),
        )?;
        if replicas <= 0 {
            return Ok(false);
        }
        return Ok(if is_pct {
            ceil_pct_of(replicas, val) > 0
        } else {
            val > 0
        });
    }
    if let Some(rv) = raw_max {
        let (val, is_pct) = parse_k8s_int_or_pct_raw(
            rv,
            &format!("PodDisruptionBudget {} maxUnavailable", py_repr(pdb_name)),
        )?;
        if replicas <= 0 {
            return Ok(false);
        }
        if is_pct {
            if val >= 100 {
                return Ok(false);
            }
            return Ok(ceil_pct_of(replicas, val) < replicas);
        }
        return Ok(val < (replicas as i128));
    }
    Ok(false)
}

pub fn normalize_ignore_kinds(ignore_kinds: &[String]) -> Result<Vec<String>, ConfigExtractError> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for raw_entry in ignore_kinds {
        validate_raw_name(raw_entry, "ignored Kubernetes kind")?;
        for part in raw_entry.split(',') {
            let kind = part.trim();
            if kind.is_empty() {
                return Err(ConfigExtractError::new("ignored Kubernetes kind cannot be empty"));
            }
            let lowered = kind.to_ascii_lowercase();
            if K8S_SUPPORTED_KINDS
                .iter()
                .any(|k| k.to_ascii_lowercase() == lowered)
                || lowered.ends_with("list")
            {
                return Err(ConfigExtractError::new(format!(
                    "cannot ignore security-modeled Kubernetes kind {}",
                    py_repr(kind)
                )));
            }
            if safe_ignorable_api_group(kind).is_none() {
                let allowed: Vec<&str> = K8S_SAFE_IGNORABLE_KIND_API_GROUPS
                    .iter()
                    .map(|(k, _)| *k)
                    .collect();
                return Err(ConfigExtractError::new(format!(
                    "cannot ignore Kubernetes kind {}: only safe non-workload, non-exposure metadata/RBAC/storage/monitoring kinds are allowed ({})",
                    py_repr(kind),
                    allowed.join(", ")
                )));
            }
            if seen.insert(kind.to_string()) {
                out.push(kind.to_string());
            }
        }
    }
    Ok(out)
}

fn validate_ignored_k8s_api_version(kind: &str, raw_api_ver: Option<&Val>) -> Result<(), ConfigExtractError> {
    let expected_group = safe_ignorable_api_group(kind).unwrap_or("");
    let expected_desc = if expected_group.is_empty() {
        "v1".to_string()
    } else {
        format!("{expected_group}/<version>")
    };
    let Some(Val::Str(raw_str)) = raw_api_ver else {
        return Err(ConfigExtractError::new(format!(
            "cannot ignore Kubernetes {kind}: missing or invalid `apiVersion` (expected {})",
            py_repr(&expected_desc)
        )));
    };
    if raw_str.trim().is_empty() {
        return Err(ConfigExtractError::new(format!(
            "cannot ignore Kubernetes {kind}: missing or invalid `apiVersion` (expected {})",
            py_repr(&expected_desc)
        )));
    }
    validate_raw_name(raw_str, &format!("Kubernetes {kind} apiVersion"))?;
    let api_ver = raw_str.trim();
    if expected_group.is_empty() {
        if api_ver != "v1" {
            return Err(ConfigExtractError::new(format!(
                "cannot ignore Kubernetes {kind} with apiVersion {}: expected core API version 'v1'",
                py_repr(api_ver)
            )));
        }
    } else {
        let Some((grp, ver)) = api_ver.split_once('/') else {
            return Err(ConfigExtractError::new(format!(
                "cannot ignore Kubernetes {kind} with apiVersion {}: expected API group {} ({})",
                py_repr(api_ver),
                py_repr(expected_group),
                py_repr(&expected_desc)
            )));
        };
        if grp != expected_group || !is_k8s_version_token(ver) {
            return Err(ConfigExtractError::new(format!(
                "cannot ignore Kubernetes {kind} with apiVersion {}: expected API group {} ({})",
                py_repr(api_ver),
                py_repr(expected_group),
                py_repr(&expected_desc)
            )));
        }
    }
    Ok(())
}

struct K8sWorkloadInfo {
    kind: String,
    raw_name: String,
    namespace: String,
    ident: String,
    replicas: i64,
    max_unavailable: i64,
    labels: Vec<(String, Val)>,
    has_pdb: bool,
    pdb_min_required: Option<i64>,
    pdb_allows_disruption: Option<bool>,
}

pub struct K8sExtractOutput {
    pub dsl: String,
    pub warnings: Vec<String>,
    pub unmodeled_kinds: BTreeMap<String, usize>,
    pub empty_reason: Option<String>,
}

struct IngressBackendRef {
    service_name: String,
    port_number: Option<i64>,
    port_name: Option<String>,
}

fn match_expression_satisfied(expr: &[(String, Val)], target_labels: &[(String, Val)]) -> bool {
    let Some(key) = map_get(expr, "key").and_then(Val::as_str) else {
        return false;
    };
    let Some(op) = map_get(expr, "operator").and_then(Val::as_str) else {
        return false;
    };
    let actual = map_get(target_labels, key).and_then(Val::as_str);
    let values: Vec<&str> = match map_get(expr, "values") {
        Some(Val::List(l)) => l.iter().filter_map(Val::as_str).collect(),
        _ => Vec::new(),
    };
    match op {
        "Exists" => actual.is_some(),
        "DoesNotExist" => actual.is_none(),
        "In" => actual.is_some_and(|v| values.contains(&v)),
        "NotIn" => actual.is_none_or(|v| !values.contains(&v)),
        _ => false,
    }
}

fn selector_matches_labels(sel: Option<&Val>, target_labels: &[(String, Val)]) -> bool {
    if is_empty_k8s_selector(sel) {
        return true;
    }
    let Some(Val::Map(m)) = sel else {
        return false;
    };
    if let Some(Val::Map(ml)) = map_get(m, "matchLabels") {
        if !ml.is_empty() && !labels_match(ml, target_labels) {
            return false;
        }
    }
    if let Some(Val::List(me)) = map_get(m, "matchExpressions") {
        for entry in me {
            let Some(em) = entry.as_map() else {
                return false;
            };
            if !match_expression_satisfied(em, target_labels) {
                return false;
            }
        }
    }
    true
}

fn k8s_netpol_allows_workload(spec: &[(String, Val)], workload_labels: &[(String, Val)]) -> bool {
    let policy_types = map_get(spec, "policyTypes");
    let has_ingress_type = matches!(
        policy_types,
        Some(Val::List(pts)) if pts.iter().any(|x| matches!(x, Val::Str(s) if s == "Ingress"))
    );
    let ingress_rules = match map_get(spec, "ingress") {
        Some(Val::List(l)) if !l.is_empty() => l,
        _ => return false,
    };
    if let Some(Val::List(_)) = policy_types {
        if !has_ingress_type {
            return false;
        }
    }
    if ingress_rules.is_empty() {
        return false;
    }
    let pod_sel = map_get(spec, "podSelector").filter(|v| !matches!(v, Val::Null));
    selector_matches_labels(pod_sel, workload_labels)
}

fn extract_backend_ref(backend: &[(String, Val)]) -> Option<IngressBackendRef> {
    if let Some(Val::Map(svc)) = map_get(backend, "service") {
        let name = map_get(svc, "name").and_then(Val::as_str)?.trim();
        if name.is_empty() {
            return None;
        }
        let port_map = map_get(svc, "port").and_then(Val::as_map);
        let port_number = port_map
            .and_then(|pm| map_get(pm, "number"))
            .and_then(Val::as_int_strict)
            .and_then(|n| i64::try_from(n).ok());
        let port_name = port_map
            .and_then(|pm| map_get(pm, "name"))
            .and_then(Val::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        return Some(IngressBackendRef {
            service_name: name.to_string(),
            port_number,
            port_name,
        });
    }
    if let Some(Val::Str(legacy_name)) = map_get(backend, "serviceName") {
        let name = legacy_name.trim();
        if name.is_empty() {
            return None;
        }
        let (port_number, port_name) = match map_get(backend, "servicePort") {
            Some(v) => {
                if let Some(n) = v.as_int_strict().and_then(|n| i64::try_from(n).ok()) {
                    (Some(n), None)
                } else if let Some(s) = v.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                    (None, Some(s.to_string()))
                } else {
                    (None, None)
                }
            }
            None => (None, None),
        };
        return Some(IngressBackendRef {
            service_name: name.to_string(),
            port_number,
            port_name,
        });
    }
    None
}

fn k8s_ingress_backend_refs(spec: &[(String, Val)]) -> Result<Vec<IngressBackendRef>, ConfigExtractError> {
    let mut out = Vec::new();
    for key in ["defaultBackend", "backend"] {
        if let Some(Val::Map(bm)) = map_get(spec, key) {
            if let Some(r) = extract_backend_ref(bm) {
                out.push(r);
            }
        }
    }
    if let Some(Val::List(rules)) = map_get(spec, "rules") {
        for rule_val in rules {
            let Some(rule) = rule_val.as_map() else {
                continue;
            };
            let Some(Val::Map(http)) = map_get(rule, "http") else {
                continue;
            };
            let Some(Val::List(paths)) = map_get(http, "paths") else {
                continue;
            };
            for path_val in paths {
                let Some(path) = path_val.as_map() else {
                    continue;
                };
                if let Some(Val::Map(bm)) = map_get(path, "backend") {
                    if let Some(r) = extract_backend_ref(bm) {
                        out.push(r);
                    }
                }
            }
        }
    }
    Ok(out)
}

fn k8s_service_matches_port(
    svc_spec: &[(String, Val)],
    port_number: Option<i64>,
    port_name: Option<&str>,
) -> bool {
    let stype = match map_get(svc_spec, "type") {
        Some(v) if v.is_truthy() => v.as_str().unwrap_or(""),
        _ => "ClusterIP",
    };
    if stype == "ExternalName" {
        return true;
    }
    if port_number.is_none() && port_name.is_none() {
        return true;
    }
    let Some(Val::List(ports)) = map_get(svc_spec, "ports") else {
        return false;
    };
    for p_val in ports {
        let Some(pm) = p_val.as_map() else {
            continue;
        };
        if let Some(num) = port_number {
            if map_get(pm, "port").and_then(Val::as_int_strict) == Some(num as i128) {
                return true;
            }
        }
        if let Some(name) = port_name {
            if map_get(pm, "name").and_then(Val::as_str) == Some(name) {
                return true;
            }
        }
    }
    false
}

fn k8s_pdb_min_required(
    spec: &[(String, Val)],
    replicas: i64,
    pdb_name: &str,
) -> Result<Option<i64>, ConfigExtractError> {
    if replicas <= 0 {
        return Ok(None);
    }
    if let Some(rv) = map_get(spec, "minAvailable").filter(|v| !matches!(v, Val::Null)) {
        let (val, is_pct) = parse_k8s_int_or_pct_raw(
            rv,
            &format!("PodDisruptionBudget {} minAvailable", py_repr(pdb_name)),
        )?;
        let req = if is_pct {
            ceil_pct_of(replicas, val)
        } else {
            i64::try_from(val).unwrap_or(i64::MAX)
        };
        return Ok(Some(req));
    }
    if let Some(rv) = map_get(spec, "maxUnavailable").filter(|v| !matches!(v, Val::Null)) {
        let (val, is_pct) = parse_k8s_int_or_pct_raw(
            rv,
            &format!("PodDisruptionBudget {} maxUnavailable", py_repr(pdb_name)),
        )?;
        let max_u = if is_pct {
            ceil_pct_of(replicas, val)
        } else {
            i64::try_from(val).unwrap_or(i64::MAX)
        };
        return Ok(Some((replicas - max_u).max(0)));
    }
    Ok(None)
}

fn k8s_pdb_allows_disruption(
    spec: &[(String, Val)],
    replicas: i64,
    pdb_name: &str,
) -> Result<bool, ConfigExtractError> {
    if replicas <= 0 {
        return Ok(true);
    }
    if let Some(rv) = map_get(spec, "minAvailable").filter(|v| !matches!(v, Val::Null)) {
        let (val, is_pct) = parse_k8s_int_or_pct_raw(
            rv,
            &format!("PodDisruptionBudget {} minAvailable", py_repr(pdb_name)),
        )?;
        let req = if is_pct {
            ceil_pct_of(replicas, val)
        } else {
            i64::try_from(val).unwrap_or(i64::MAX)
        };
        return Ok(req < replicas);
    }
    if let Some(rv) = map_get(spec, "maxUnavailable").filter(|v| !matches!(v, Val::Null)) {
        let (val, is_pct) = parse_k8s_int_or_pct_raw(
            rv,
            &format!("PodDisruptionBudget {} maxUnavailable", py_repr(pdb_name)),
        )?;
        let max_u = if is_pct {
            ceil_pct_of(replicas, val)
        } else {
            i64::try_from(val).unwrap_or(i64::MAX)
        };
        return Ok(max_u >= 1);
    }
    Ok(true)
}

pub fn extract_k8s(
    text: &str,
    max_replicas: i64,
    emit_pools: bool,
    ignore_kinds: &[String],
) -> Result<(String, Vec<String>), ConfigExtractError> {
    let out = extract_k8s_with_options(text, max_replicas, emit_pools, ignore_kinds, false, false)?;
    if let Some(reason) = out.empty_reason {
        return Err(ConfigExtractError::new(reason));
    }
    Ok((out.dsl, out.warnings))
}

pub fn extract_k8s_with_options(
    text: &str,
    max_replicas: i64,
    emit_pools: bool,
    ignore_kinds: &[String],
    skip_unmodeled_kinds: bool,
    emit_interaction_facts: bool,
) -> Result<K8sExtractOutput, ConfigExtractError> {
    validate_max_replicas(max_replicas)?;
    let normalized_ignore: HashSet<String> = normalize_ignore_kinds(ignore_kinds)?.into_iter().collect();
    let docs = try_parse_json_or_yaml(text)?;
    let manifests = flatten_k8s_docs(&docs)?;
    if manifests.is_empty() {
        return Err(ConfigExtractError::new(
            "Kubernetes config contains no manifest resources",
        ));
    }

    let mut workloads: Vec<(String, String, String, Vec<(String, Val)>)> = Vec::new();
    let mut services: Vec<(String, String, Vec<(String, Val)>)> = Vec::new();
    let mut ingresses: Vec<(String, String, Vec<(String, Val)>)> = Vec::new();
    let mut pdbs: Vec<(String, String, Vec<(String, Val)>)> = Vec::new();
    let mut netpols: Vec<(String, String, Vec<(String, Val)>)> = Vec::new();
    let mut ignored_counts: BTreeMap<String, usize> = BTreeMap::new();
    let mut unmodeled_counts: BTreeMap<String, usize> = BTreeMap::new();

    for m in manifests {
        let kind = match map_get(&m, "kind") {
            Some(Val::Str(k)) => k.clone(),
            _ => unreachable!(),
        };
        if !is_k8s_supported_kind(&kind) {
            if normalized_ignore.contains(&kind) {
                validate_ignored_k8s_api_version(&kind, map_get(&m, "apiVersion"))?;
                *ignored_counts.entry(kind).or_insert(0) += 1;
                continue;
            }
            if skip_unmodeled_kinds {
                let lowered = kind.to_ascii_lowercase();
                if K8S_SUPPORTED_KINDS
                    .iter()
                    .any(|k| k.to_ascii_lowercase() == lowered)
                {
                    let mut supported_sorted: Vec<&str> = K8S_SUPPORTED_KINDS.to_vec();
                    supported_sorted.sort();
                    return Err(ConfigExtractError::new(format!(
                        "unsupported Kubernetes kind {} (supported: {})",
                        py_repr(&kind),
                        supported_sorted.join(", ")
                    )));
                }
                validate_raw_name(&kind, "Kubernetes kind")?;
                *unmodeled_counts.entry(kind).or_insert(0) += 1;
                continue;
            }
            let mut supported_sorted: Vec<&str> = K8S_SUPPORTED_KINDS.to_vec();
            supported_sorted.sort();
            return Err(ConfigExtractError::new(format!(
                "unsupported Kubernetes kind {} (supported: {})",
                py_repr(&kind),
                supported_sorted.join(", ")
            )));
        }

        let meta_map: Option<&[(String, Val)]> = match map_get(&m, "metadata") {
            None | Some(Val::Null) => None,
            Some(Val::Map(mm)) => Some(mm.as_slice()),
            Some(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes {kind} `metadata` must be a mapping"
                )));
            }
        };

        let raw_name = meta_map.and_then(|mm| map_get(mm, "name")).filter(|v| !matches!(v, Val::Null));
        if let Some(rn) = raw_name {
            match rn.as_str() {
                Some(s) => {
                    validate_raw_name(s, &format!("Kubernetes {kind} name"))?;
                }
                None => {
                    return Err(ConfigExtractError::new(format!(
                        "Kubernetes {kind} name must be a string, got {}",
                        rn.py_type_name()
                    )));
                }
            }
        }

        let ns = match meta_map
            .and_then(|mm| map_get(mm, "namespace"))
            .filter(|v| !matches!(v, Val::Null))
        {
            Some(raw_ns) => match raw_ns.as_str() {
                Some(s) => {
                    validate_raw_name(s, &format!("Kubernetes {kind} namespace"))?;
                    let t = s.trim();
                    if t.is_empty() {
                        return Err(ConfigExtractError::new(format!(
                            "Kubernetes {kind} has empty `metadata.namespace`"
                        )));
                    }
                    t.to_string()
                }
                None => {
                    return Err(ConfigExtractError::new(format!(
                        "Kubernetes {kind} namespace must be a string, got {}",
                        raw_ns.py_type_name()
                    )));
                }
            },
            None => "default".to_string(),
        };

        let spec: Vec<(String, Val)> = match map_get(&m, "spec") {
            None | Some(Val::Null) => Vec::new(),
            Some(Val::Map(sm)) => sm.clone(),
            Some(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes {kind} `spec` must be a mapping"
                )));
            }
        };

        let rn_trimmed = raw_name.and_then(Val::as_str).map(str::trim).filter(|s| !s.is_empty());

        if K8S_WORKLOAD_KINDS.contains(&kind.as_str()) {
            let Some(wname) = rn_trimmed else {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes {kind} requires `metadata.name`"
                )));
            };
            workloads.push((kind, wname.to_string(), ns, spec));
        } else if kind == "Service" {
            let sname = rn_trimmed
                .map(str::to_string)
                .unwrap_or_else(|| format!("service_{}", services.len()));
            services.push((sname, ns, spec));
        } else if kind == "Ingress" {
            let iname = rn_trimmed
                .map(str::to_string)
                .unwrap_or_else(|| format!("ingress_{}", ingresses.len()));
            ingresses.push((iname, ns, spec));
        } else if kind == "PodDisruptionBudget" {
            let pname = rn_trimmed
                .map(str::to_string)
                .unwrap_or_else(|| format!("pdb_{}", pdbs.len()));
            pdbs.push((pname, ns, spec));
        } else if kind == "NetworkPolicy" {
            let npname = rn_trimmed
                .map(str::to_string)
                .unwrap_or_else(|| format!("netpol_{}", netpols.len()));
            netpols.push((npname, ns, spec));
        }
    }

    if workloads.is_empty()
        && services.is_empty()
        && ingresses.is_empty()
        && pdbs.is_empty()
        && netpols.is_empty()
    {
        if !unmodeled_counts.is_empty() {
            let unmodeled_summary = unmodeled_counts
                .iter()
                .map(|(k, v)| format!("{k}: {v}"))
                .collect::<Vec<_>>()
                .join(", ");
            return Ok(K8sExtractOutput {
                dsl: String::new(),
                warnings: Vec::new(),
                unmodeled_kinds: unmodeled_counts,
                empty_reason: Some(format!(
                    "Kubernetes config contains no modeled resources; unmodeled kinds skipped (not checked): {unmodeled_summary}"
                )),
            });
        }
        if !ignored_counts.is_empty() {
            let ignored_str = ignored_counts.keys().cloned().collect::<Vec<_>>().join(", ");
            return Ok(K8sExtractOutput {
                dsl: String::new(),
                warnings: Vec::new(),
                unmodeled_kinds: unmodeled_counts,
                empty_reason: Some(format!(
                    "Kubernetes config contains no modeled resources after ignoring kinds: {ignored_str}"
                )),
            });
        }
        return Err(ConfigExtractError::new(
            "Kubernetes config contains no manifest resources",
        ));
    }

    workloads.sort_by(|a, b| {
        let da = dsl_ident(&a.1).unwrap_or_default();
        let db = dsl_ident(&b.1).unwrap_or_default();
        (da, &a.1, &a.2, &a.0).cmp(&(db, &b.1, &b.2, &b.0))
    });

    let mut used_w_idents: HashMap<String, String> = HashMap::new();
    let mut workload_infos: Vec<K8sWorkloadInfo> = Vec::new();
    let mut has_public_ingress = false;

    for (kind, name, ns, spec) in workloads {
        let w = register_ident(&name, &mut used_w_idents, &format!("Kubernetes {kind}"))?;
        let replicas: i64 = match map_get(&spec, "replicas") {
            None | Some(Val::Null) => 1,
            Some(v) => match v.as_int_strict() {
                Some(n) if n >= 0 => match i64::try_from(n) {
                    Ok(i) => i,
                    Err(_) => {
                        return Err(ConfigExtractError::new(format!(
                            "Kubernetes {kind} {} has replicas={n} exceeding max_replicas={max_replicas}",
                            py_repr(&name)
                        )));
                    }
                },
                _ => {
                    return Err(ConfigExtractError::new(format!(
                        "Kubernetes {kind} {} has invalid replicas {}",
                        py_repr(&name),
                        v.py_repr()
                    )));
                }
            },
        };
        if replicas > max_replicas {
            return Err(ConfigExtractError::new(format!(
                "Kubernetes {kind} {} has replicas={replicas} exceeding max_replicas={max_replicas}",
                py_repr(&name)
            )));
        }

        let strat_key = if kind == "Deployment" {
            "strategy"
        } else {
            "updateStrategy"
        };
        let strat: &[(String, Val)] = match map_get(&spec, strat_key) {
            None => &[],
            Some(v) if !v.is_truthy() => &[],
            Some(Val::Map(m)) => m.as_slice(),
            Some(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes {kind} {} `{strat_key}` must be a mapping",
                    py_repr(&name)
                )));
            }
        };
        let is_recreate = matches!(map_get(strat, "type"), Some(Val::Str(t)) if t == "Recreate");
        let max_unavail = if is_recreate {
            replicas
        } else {
            let ru: &[(String, Val)] = match map_get(strat, "rollingUpdate") {
                None => &[],
                Some(v) if !v.is_truthy() => &[],
                Some(Val::Map(m)) => m.as_slice(),
                Some(_) => {
                    return Err(ConfigExtractError::new(format!(
                        "Kubernetes {kind} {} `rollingUpdate` must be a mapping",
                        py_repr(&name)
                    )));
                }
            };
            match map_get(ru, "maxUnavailable") {
                None | Some(Val::Null) => {
                    if kind == "StatefulSet" {
                        1
                    } else {
                        (replicas * 25) / 100
                    }
                }
                Some(raw_mu) => parse_k8s_int_or_pct(
                    raw_mu,
                    replicas,
                    false,
                    &format!("{kind} {} maxUnavailable", py_repr(&name)),
                    max_replicas,
                )?,
            }
        };

        let tpl_map: &[(String, Val)] = match map_get(&spec, "template") {
            None | Some(Val::Null) => &[],
            Some(Val::Map(m)) => m.as_slice(),
            Some(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes {kind} {} `template` must be a mapping",
                    py_repr(&name)
                )));
            }
        };
        let tpl_labels: Vec<(String, Val)> = match map_get(tpl_map, "metadata") {
            Some(Val::Map(mm)) => match map_get(mm, "labels") {
                Some(Val::Map(lm)) => lm.clone(),
                _ => Vec::new(),
            },
            _ => Vec::new(),
        };
        if k8s_pod_spec_has_host_exposure(map_get(tpl_map, "spec"), &kind, &name)? {
            has_public_ingress = true;
        }

        workload_infos.push(K8sWorkloadInfo {
            kind,
            raw_name: name,
            namespace: ns,
            ident: w,
            replicas,
            max_unavailable: max_unavail,
            labels: tpl_labels,
            has_pdb: false,
            pdb_min_required: None,
            pdb_allows_disruption: None,
        });
    }

    let mut has_loadbalancer = false;
    let mut has_nodeport = false;
    for (_svc_name, _svc_ns, spec) in &services {
        let stype = match map_get(spec, "type") {
            Some(v) if v.is_truthy() => v.as_str().unwrap_or(""),
            _ => "ClusterIP",
        };
        if stype == "LoadBalancer" {
            has_loadbalancer = true;
            has_public_ingress = true;
        } else if stype == "NodePort" {
            has_nodeport = true;
            has_public_ingress = true;
        }
        if let Some(Val::List(ext_ips)) = map_get(spec, "externalIPs") {
            if !ext_ips.is_empty() {
                has_public_ingress = true;
            }
        }
    }

    for (_ing_name, _ing_ns, spec) in &ingresses {
        if k8s_ingress_is_public(spec)? {
            has_public_ingress = true;
        }
    }

    let mut has_broad_public_ingress = has_public_ingress;

    let (has_network_policy, default_deny_ingress) = if netpols.is_empty() {
        (false, false)
    } else {
        let netpol_namespaces: BTreeSet<String> =
            netpols.iter().map(|(_, ns, _)| ns.clone()).collect();
        let (has_np, target_namespaces): (bool, BTreeSet<String>) = if !workload_infos.is_empty() {
            let workload_ns: BTreeSet<String> =
                workload_infos.iter().map(|wi| wi.namespace.clone()).collect();
            let sub = workload_ns.is_subset(&netpol_namespaces);
            (sub, workload_ns)
        } else {
            (true, netpol_namespaces.clone())
        };

        let mut ns_analysis: HashMap<String, (bool, bool, bool)> = HashMap::new();
        for ns in &netpol_namespaces {
            let ns_specs: Vec<&[(String, Val)]> = netpols
                .iter()
                .filter(|(_, np_ns, _)| np_ns == ns)
                .map(|(_, _, sp)| sp.as_slice())
                .collect();
            let (has_deny, has_allow_all, ipblock_covers_all, ipblock_covers_broad) =
                analyze_namespace_netpols(&ns_specs)?;
            ns_analysis.insert(ns.clone(), (has_deny, has_allow_all, ipblock_covers_all));
            if ipblock_covers_all {
                has_public_ingress = true;
                has_broad_public_ingress = true;
            } else if ipblock_covers_broad {
                has_broad_public_ingress = true;
            }
        }

        let mut def_deny = !target_namespaces.is_empty();
        for ns in &target_namespaces {
            let &(has_deny, has_allow_all, _) = ns_analysis.get(ns).unwrap_or(&(false, false, false));
            if !(has_deny && !has_allow_all) {
                def_deny = false;
                break;
            }
        }
        (has_np, def_deny)
    };

    pdbs.sort_by(|a, b| {
        let da = dsl_ident(&a.0).unwrap_or_default();
        let db = dsl_ident(&b.0).unwrap_or_default();
        (da, &a.0, &a.1).cmp(&(db, &b.0, &b.1))
    });
    let mut used_pdb_idents: HashMap<String, String> = HashMap::new();
    let mut used_pdb_vars: HashMap<String, String> = HashMap::new();
    let mut pdb_entries: Vec<(String, String, i64)> = Vec::new();
    let mut any_standalone_effective_pdb = false;

    for (pdb_name, pdb_ns, spec) in &pdbs {
        let p_ident = register_ident(pdb_name, &mut used_pdb_idents, "Kubernetes PodDisruptionBudget")?;
        let sel_map: Option<&[(String, Val)]> = match map_get(spec, "selector") {
            None | Some(Val::Null) => None,
            Some(Val::Map(m)) => Some(m.as_slice()),
            Some(_) => {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes PodDisruptionBudget {} `selector` must be a mapping",
                    py_repr(pdb_name)
                )));
            }
        };
        let match_labels = sel_map
            .and_then(|m| map_get(m, "matchLabels"))
            .and_then(Val::as_map);
        let match_all_in_ns = sel_map.is_some_and(|m| m.is_empty());

        let mut matched_indices: Vec<usize> = Vec::new();
        if let Some(ml) = match_labels {
            if !ml.is_empty() {
                for (idx, wi) in workload_infos.iter().enumerate() {
                    if &wi.namespace == pdb_ns && labels_match(ml, &wi.labels) {
                        matched_indices.push(idx);
                    }
                }
            }
        } else if match_all_in_ns {
            for (idx, wi) in workload_infos.iter().enumerate() {
                if &wi.namespace == pdb_ns {
                    matched_indices.push(idx);
                }
            }
        }

        if !matched_indices.is_empty() {
            for &idx in &matched_indices {
                let rep = workload_infos[idx].replicas;
                if k8s_pdb_is_effective(spec, rep, pdb_name)? {
                    workload_infos[idx].has_pdb = true;
                }
                if let Some(req) = k8s_pdb_min_required(spec, rep, pdb_name)? {
                    let prev = workload_infos[idx].pdb_min_required.unwrap_or(0);
                    workload_infos[idx].pdb_min_required = Some(prev.max(req));
                }
                let allows = k8s_pdb_allows_disruption(spec, rep, pdb_name)?;
                let prev_allows = workload_infos[idx].pdb_allows_disruption.unwrap_or(true);
                workload_infos[idx].pdb_allows_disruption = Some(prev_allows && allows);
            }
        } else if workload_infos.is_empty() {
            if k8s_pdb_is_effective(spec, 1, pdb_name)? {
                any_standalone_effective_pdb = true;
            }
        } else {
            k8s_pdb_is_effective(spec, 1, pdb_name)?;
        }

        if let Some(raw_min_avail) = map_get(spec, "minAvailable").filter(|v| !matches!(v, Val::Null)) {
            let replica_targets: Vec<i64> = if !matched_indices.is_empty() {
                matched_indices
                    .iter()
                    .map(|&idx| workload_infos[idx].replicas)
                    .collect()
            } else {
                vec![1]
            };
            let mut min_avail = i64::MAX;
            for r_cnt in replica_targets {
                let cv = parse_k8s_int_or_pct(
                    raw_min_avail,
                    r_cnt,
                    true,
                    &format!("PodDisruptionBudget {} minAvailable", py_repr(pdb_name)),
                    max_replicas,
                )?;
                if cv < min_avail {
                    min_avail = cv;
                }
            }
            let var_name = if p_ident.ends_with("_pdb") {
                format!("cfg_{p_ident}_min_available")
            } else {
                format!("cfg_{p_ident}_pdb_min_available")
            };
            if let Some(prev_pdb) = used_pdb_vars.get(&var_name) {
                return Err(ConfigExtractError::new(format!(
                    "Kubernetes PodDisruptionBudget {} collides with {} on {}",
                    py_repr(pdb_name),
                    py_repr(prev_pdb),
                    py_repr(&var_name)
                )));
            }
            used_pdb_vars.insert(var_name.clone(), pdb_name.clone());
            pdb_entries.push((pdb_name.clone(), var_name, min_avail));
        }
    }

    let has_pdb = if !workload_infos.is_empty() {
        workload_infos.iter().any(|wi| wi.has_pdb)
    } else {
        any_standalone_effective_pdb
    };

    let mut used_dsl_vars: HashSet<String> = HashSet::new();
    let mut lines = render_header("k8s", max_replicas);
    let mut warnings = Vec::new();
    if !ignored_counts.is_empty() {
        let total_ignored: usize = ignored_counts.values().sum();
        let summary = ignored_counts
            .iter()
            .map(|(k, v)| format!("{k}: {v}"))
            .collect::<Vec<_>>()
            .join(", ");
        warnings.push(format!(
            "[extract] WARNING: ignored {total_ignored} Kubernetes resource(s) via --ignore-kind ({summary})"
        ));
        let keys_joined = ignored_counts.keys().cloned().collect::<Vec<_>>().join(", ");
        lines.push(sanitize_comment(&format!(
            "# WARNING: ignored unmodeled K8s kinds (opt-in): {keys_joined}"
        )));
    }

    lines.extend(bool_assume("has_loadbalancer", has_loadbalancer, Some(&mut used_dsl_vars))?);
    lines.extend(bool_assume("has_nodeport", has_nodeport, Some(&mut used_dsl_vars))?);
    lines.extend(bool_assume("has_public_ingress", has_public_ingress, Some(&mut used_dsl_vars))?);
    lines.extend(bool_assume(
        "has_broad_public_ingress",
        has_broad_public_ingress,
        Some(&mut used_dsl_vars),
    )?);
    lines.extend(bool_assume(
        "has_network_policy",
        has_network_policy,
        Some(&mut used_dsl_vars),
    )?);
    lines.extend(bool_assume(
        "default_deny_ingress",
        default_deny_ingress,
        Some(&mut used_dsl_vars),
    )?);
    lines.extend(bool_assume("has_pdb", has_pdb, Some(&mut used_dsl_vars))?);

    for wi in &workload_infos {
        let w = &wi.ident;
        lines.push(format!("# {}: {}", wi.kind, sanitize_comment(&wi.raw_name)));
        lines.extend(int_assume(
            &format!("cfg_{w}_replicas"),
            0,
            max_replicas,
            wi.replicas,
            Some(&mut used_dsl_vars),
        )?);
        lines.extend(int_assume(
            &format!("cfg_{w}_max_unavailable"),
            0,
            max_replicas,
            wi.max_unavailable,
            Some(&mut used_dsl_vars),
        )?);
        lines.extend(bool_assume(
            &format!("cfg_{w}_has_pdb"),
            wi.has_pdb,
            Some(&mut used_dsl_vars),
        )?);
    }

    for (pdb_name, var_name, min_avail) in pdb_entries {
        lines.push(format!("# PodDisruptionBudget: {}", sanitize_comment(&pdb_name)));
        lines.extend(int_assume(
            &var_name,
            0,
            max_replicas,
            min_avail,
            Some(&mut used_dsl_vars),
        )?);
    }

    if emit_pools && !workload_infos.is_empty() {
        lines.push(format!("pool workloads {} {{", workload_infos.len()));
        lines.push(format!("  replicas: int 0..{max_replicas}"));
        lines.push(format!("  max_unavailable: int 0..{max_replicas}"));
        lines.push("  has_pdb: bool".to_string());
        lines.push("}".to_string());
        for (idx, wi) in workload_infos.iter().enumerate() {
            let pdb_e = if wi.has_pdb {
                format!("workloads[{idx}].has_pdb")
            } else {
                format!("not workloads[{idx}].has_pdb")
            };
            lines.push(format!(
                "assume workloads[{idx}].replicas == {} and workloads[{idx}].max_unavailable == {} and {pdb_e}",
                wi.replicas, wi.max_unavailable
            ));
        }
    }

    if emit_interaction_facts {
        // Track namespaces with a default-deny ingress policy (excluding allow-all override).
        let mut deny_namespaces: BTreeSet<String> = BTreeSet::new();
        let netpol_namespaces: BTreeSet<String> =
            netpols.iter().map(|(_, ns, _)| ns.clone()).collect();
        for ns in &netpol_namespaces {
            let ns_specs: Vec<&[(String, Val)]> = netpols
                .iter()
                .filter(|(_, np_ns, _)| np_ns == ns)
                .map(|(_, _, sp)| sp.as_slice())
                .collect();
            let (has_deny, has_allow_all, _, _) = analyze_namespace_netpols(&ns_specs)?;
            if has_deny && !has_allow_all {
                deny_namespaces.insert(ns.clone());
            }
        }

        // Index Services by (namespace, name) for Ingress backend resolution and exposure tracing.
        let mut svc_by_ns_name: HashMap<(&str, &str), &[(String, Val)]> = HashMap::new();
        for (sname, sns, sspec) in &services {
            svc_by_ns_name.insert((sns.as_str(), sname.as_str()), sspec.as_slice());
        }

        let mut exposed_workloads: BTreeSet<usize> = BTreeSet::new();
        for (_sname, sns, sspec) in &services {
            let stype = match map_get(sspec, "type") {
                Some(v) if v.is_truthy() => v.as_str().unwrap_or(""),
                _ => "ClusterIP",
            };
            let ext_ips = matches!(map_get(sspec, "externalIPs"), Some(Val::List(l)) if !l.is_empty());
            if stype == "LoadBalancer" || stype == "NodePort" || ext_ips {
                if let Some(Val::Map(sel)) = map_get(sspec, "selector") {
                    if !sel.is_empty() {
                        for (idx, wi) in workload_infos.iter().enumerate() {
                            if &wi.namespace == sns && labels_match(sel, &wi.labels) {
                                exposed_workloads.insert(idx);
                            }
                        }
                    }
                }
            }
        }

        let mut ing_sorted: Vec<(&str, &str, &[(String, Val)])> = ingresses
            .iter()
            .map(|(n, ns, sp)| (n.as_str(), ns.as_str(), sp.as_slice()))
            .collect();
        ing_sorted.sort_by(|a, b| {
            let da = dsl_ident(a.0).unwrap_or_default();
            let db = dsl_ident(b.0).unwrap_or_default();
            (da, a.0, a.1).cmp(&(db, b.0, b.1))
        });
        let mut used_ing_idents: HashMap<String, String> = HashMap::new();
        let mut ing_interaction_facts: Vec<(String, String, bool)> = Vec::new();
        for (iname, ins, ispec) in ing_sorted {
            let refs = k8s_ingress_backend_refs(ispec)?;
            if refs.is_empty() {
                continue;
            }
            let raw_key = if ins == "default" {
                iname.to_string()
            } else {
                format!("{ins}_{iname}")
            };
            let i_ident = register_ident(&raw_key, &mut used_ing_idents, "Kubernetes Ingress")?;
            let mut all_resolved = true;
            for r in &refs {
                let Some(sspec) = svc_by_ns_name.get(&(ins, r.service_name.as_str())) else {
                    all_resolved = false;
                    continue;
                };
                if !k8s_service_matches_port(sspec, r.port_number, r.port_name.as_deref()) {
                    all_resolved = false;
                }
                if let Some(Val::Map(sel)) = map_get(sspec, "selector") {
                    if !sel.is_empty() {
                        for (idx, wi) in workload_infos.iter().enumerate() {
                            if wi.namespace == ins && labels_match(sel, &wi.labels) {
                                exposed_workloads.insert(idx);
                            }
                        }
                    }
                }
            }
            ing_interaction_facts.push((iname.to_string(), i_ident, all_resolved));
        }

        if !workload_infos.is_empty() || !ing_interaction_facts.is_empty() {
            lines.push("# multi-resource interactions".to_string());
        }
        for (idx, wi) in workload_infos.iter().enumerate() {
            let w = &wi.ident;
            let avail_during_rollout = (wi.replicas - wi.max_unavailable).max(0);
            let rollout_safe = wi.replicas == 0
                || (avail_during_rollout >= 1
                    && wi
                        .pdb_min_required
                        .is_none_or(|req| avail_during_rollout >= req));
            lines.extend(bool_assume(
                &format!("cfg_{w}_rollout_safe"),
                rollout_safe,
                Some(&mut used_dsl_vars),
            )?);
            if let Some(allows) = wi.pdb_allows_disruption {
                lines.extend(bool_assume(
                    &format!("cfg_{w}_pdb_allows_disruption"),
                    allows,
                    Some(&mut used_dsl_vars),
                )?);
            }
            if exposed_workloads.contains(&idx) && deny_namespaces.contains(&wi.namespace) {
                let allowed = netpols
                    .iter()
                    .filter(|(_, np_ns, _)| np_ns == &wi.namespace)
                    .any(|(_, _, np_spec)| k8s_netpol_allows_workload(np_spec, &wi.labels));
                lines.extend(bool_assume(
                    &format!("cfg_{w}_exposed_netpol_allowed"),
                    allowed,
                    Some(&mut used_dsl_vars),
                )?);
            }
        }
        for (iname, i_ident, all_resolved) in ing_interaction_facts {
            lines.push(format!("# Ingress: {}", sanitize_comment(&iname)));
            lines.extend(bool_assume(
                &format!("ing_{i_ident}_backends_resolved"),
                all_resolved,
                Some(&mut used_dsl_vars),
            )?);
        }
    }

    if !unmodeled_counts.is_empty() {
        let keys_joined = unmodeled_counts
            .iter()
            .map(|(k, v)| format!("{k}: {v}"))
            .collect::<Vec<_>>()
            .join(", ");
        lines.push(sanitize_comment(&format!(
            "# WARNING: unmodeled K8s kinds skipped (not checked): {keys_joined}"
        )));
    }

    let mut out = lines.join("\n");
    out.push('\n');
    Ok(K8sExtractOutput {
        dsl: out,
        warnings,
        unmodeled_kinds: unmodeled_counts,
        empty_reason: None,
    })
}
