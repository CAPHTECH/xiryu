//! Terraform plan JSON (`planned_values.root_module`) extractor.

use std::collections::{BTreeSet, HashMap, HashSet};

use super::cidr::{
    cidr_list_is_broad_public, cidr_list_is_external, cidr_list_is_public, is_azure_non_cidr_prefix,
    nets_cover_all, parse_cidr_entries, parse_cidr_str_entries,
};
use super::yaml::{is_valid_int_str, map_get, parse_json_no_dups, JsonErr, Val};
use super::{
    bool_assume, dsl_ident, int_assume, py_repr, py_repr_list, register_ident, render_header,
    validate_max_replicas, validate_raw_name, ConfigExtractError, DB_PORTS,
};

const AWS_SG_TYPES: &[&str] = &["aws_security_group", "aws_default_security_group"];

const TF_DB_TYPES: &[&str] = &[
    "aws_db_instance",
    "aws_rds_cluster",
    "aws_rds_cluster_instance",
    "aws_redshift_cluster",
    "aws_docdb_cluster",
    "aws_neptune_cluster",
    "aws_elasticache_cluster",
    "aws_elasticache_replication_group",
    "aws_memorydb_cluster",
    "aws_opensearch_domain",
    "aws_elasticsearch_domain",
    "google_sql_database_instance",
    "azurerm_postgresql_server",
    "azurerm_postgresql_flexible_server",
    "azurerm_mysql_server",
    "azurerm_mysql_flexible_server",
    "azurerm_mssql_server",
];

const TF_STORAGE_TYPES: &[&str] = &[
    "aws_ebs_volume",
    "aws_efs_file_system",
    "aws_db_instance",
    "aws_rds_cluster",
    "aws_rds_cluster_instance",
    "aws_redshift_cluster",
    "aws_docdb_cluster",
    "aws_neptune_cluster",
    "aws_s3_bucket",
];

const TF_COUNT_TYPES: &[&str] = &[
    "aws_instance",
    "aws_autoscaling_group",
    "aws_ecs_service",
    "aws_eks_node_group",
    "aws_db_instance",
    "aws_rds_cluster",
    "aws_rds_cluster_instance",
    "google_compute_instance",
    "google_container_node_pool",
    "azurerm_linux_virtual_machine",
    "azurerm_windows_virtual_machine",
    "azurerm_kubernetes_cluster_node_pool",
];

const TF_COUNT_ATTRS: &[&str] = &[
    "desired_capacity",
    "desired_count",
    "replica_count",
    "replicas",
    "node_count",
    "instance_count",
    "number_of_nodes",
    "count",
];

const TF_BENIGN_UNKNOWN_FIELDS: &[&str] = &[
    "id",
    "arn",
    "uid",
    "self_link",
    "etag",
    "tags_all",
    "owner_id",
    "creation_date",
    "create_time",
    "update_time",
    "last_modified",
    "endpoint",
    "address",
    "hosted_zone_id",
    "resource_id",
    "status",
    "state",
];

const TF_NON_MANAGED_REF_ROOTS: &[&str] = &[
    "var",
    "local",
    "data",
    "path",
    "each",
    "count",
    "self",
    "terraform",
];

fn has_unknown_true(val: &Val) -> bool {
    match val {
        Val::Bool(true) => true,
        Val::Map(entries) => entries.iter().any(|(_, v)| has_unknown_true(v)),
        Val::List(items) => items.iter().any(has_unknown_true),
        _ => false,
    }
}

fn find_unknown_non_benign_field(
    obj: &Val,
    path: &str,
    allow_resolved_sg_id: bool,
    allowed_top_fields: &HashSet<String>,
) -> Option<String> {
    if matches!(obj, Val::Bool(true)) {
        return Some(if path.is_empty() {
            "<resource>".to_string()
        } else {
            path.to_string()
        });
    }
    if let Some(entries) = obj.as_map() {
        for (k, v) in entries {
            let cur_path = if path.is_empty() {
                k.clone()
            } else {
                format!("{path}.{k}")
            };
            if !has_unknown_true(v) {
                continue;
            }
            if TF_BENIGN_UNKNOWN_FIELDS.contains(&k.as_str()) {
                continue;
            }
            if path.is_empty()
                && ((allow_resolved_sg_id && k == "security_group_id" && matches!(v, Val::Bool(true)))
                    || (allowed_top_fields.contains(k.as_str())
                        && (matches!(v, Val::Bool(true))
                            || matches!(v, Val::List(l) if l.iter().all(|x| matches!(x, Val::Bool(_)))))))
            {
                continue;
            }
            if matches!(v, Val::Map(_) | Val::List(_)) {
                if let Some(nested) = find_unknown_non_benign_field(v, &cur_path, false, allowed_top_fields) {
                    return Some(nested);
                }
            } else {
                return Some(cur_path);
            }
        }
    } else if let Some(items) = obj.as_list() {
        for (idx, item) in items.iter().enumerate() {
            if !has_unknown_true(item) {
                continue;
            }
            let cur_path = format!("{path}[{idx}]");
            if matches!(item, Val::Map(_) | Val::List(_)) {
                if let Some(nested) = find_unknown_non_benign_field(item, &cur_path, false, allowed_top_fields) {
                    return Some(nested);
                }
            } else {
                return Some(cur_path);
            }
        }
    }
    None
}

pub fn split_tf_addr_segments(s: &str) -> Option<Vec<String>> {
    if s.is_empty() {
        return None;
    }
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    let mut segments = Vec::new();
    let mut cur = String::new();
    let mut bracket_depth = 0usize;
    let mut in_quote: Option<char> = None;
    let mut i = 0usize;
    while i < n {
        let ch = chars[i];
        if let Some(q) = in_quote {
            cur.push(ch);
            if ch == '\\' && q == '"' {
                if i + 1 >= n {
                    return None;
                }
                cur.push(chars[i + 1]);
                i += 2;
                continue;
            }
            if ch == q {
                in_quote = None;
            }
        } else if bracket_depth > 0 && (ch == '"' || ch == '\'') {
            in_quote = Some(ch);
            cur.push(ch);
        } else if ch == '[' {
            bracket_depth += 1;
            cur.push(ch);
        } else if ch == ']' {
            if bracket_depth == 0 {
                return None;
            }
            bracket_depth -= 1;
            cur.push(ch);
        } else if ch == '.' && bracket_depth == 0 {
            if cur.is_empty() {
                return None;
            }
            segments.push(std::mem::take(&mut cur));
        } else {
            cur.push(ch);
        }
        i += 1;
    }
    if in_quote.is_some() || bracket_depth != 0 || cur.is_empty() {
        return None;
    }
    segments.push(cur);
    Some(segments)
}

pub fn strip_tf_index_brackets(addr: &str) -> String {
    if !addr.contains('[') {
        return addr.to_string();
    }
    let chars: Vec<char> = addr.chars().collect();
    let n = chars.len();
    let mut out = String::new();
    let mut bracket_depth = 0usize;
    let mut in_quote: Option<char> = None;
    let mut i = 0usize;
    while i < n {
        let ch = chars[i];
        if let Some(q) = in_quote {
            if ch == '\\' && q == '"' && i + 1 < n {
                i += 2;
                continue;
            }
            if ch == q {
                in_quote = None;
            }
        } else if bracket_depth > 0 && (ch == '"' || ch == '\'') {
            in_quote = Some(ch);
        } else if ch == '[' {
            bracket_depth += 1;
        } else if ch == ']' && bracket_depth > 0 {
            bracket_depth -= 1;
        } else if bracket_depth == 0 {
            out.push(ch);
        }
        i += 1;
    }
    out
}

fn nonres_ref_token(raw: &str, mod_prefix: &str) -> String {
    let scoped = if mod_prefix.is_empty() {
        raw.to_string()
    } else {
        format!("{mod_prefix}.{raw}")
    };
    format!("<nonres:{scoped}>")
}

fn extract_tf_ref_resource_addr(ref_val: &Val, mod_prefix: &str) -> String {
    let Some(raw_s) = ref_val.as_str() else {
        return nonres_ref_token(&ref_val.py_repr(), mod_prefix);
    };
    let s = raw_s.trim();
    if s.is_empty() {
        return nonres_ref_token(&ref_val.py_repr(), mod_prefix);
    }
    let Some(parts) = split_tf_addr_segments(s) else {
        return nonres_ref_token(s, mod_prefix);
    };
    let root0 = parts[0].split('[').next().unwrap_or(&parts[0]);
    if TF_NON_MANAGED_REF_ROOTS.contains(&root0) {
        return nonres_ref_token(s, mod_prefix);
    }
    let mut idx = 0usize;
    while idx + 1 < parts.len() && parts[idx] == "module" {
        idx += 2;
    }
    if idx > 0 && idx == parts.len() - 1 {
        return nonres_ref_token(s, mod_prefix);
    }
    if idx + 1 >= parts.len() {
        return nonres_ref_token(s, mod_prefix);
    }
    let tail_root = parts[idx].split('[').next().unwrap_or(&parts[idx]);
    if TF_NON_MANAGED_REF_ROOTS.contains(&tail_root) || tail_root == "module" {
        return nonres_ref_token(s, mod_prefix);
    }
    let base_addr = parts[..idx + 2].join(".");
    if !mod_prefix.is_empty() && !base_addr.starts_with(&format!("{mod_prefix}.")) {
        format!("{mod_prefix}.{base_addr}")
    } else {
        base_addr
    }
}

fn as_dict_list<'a>(val: Option<&'a Val>) -> Vec<&'a [(String, Val)]> {
    match val {
        Some(Val::Map(m)) => vec![m.as_slice()],
        Some(Val::List(l)) => l.iter().filter_map(Val::as_map).collect(),
        _ => Vec::new(),
    }
}

fn resolve_tf_expr_refs(
    expr: Option<&Val>,
    mod_prefix: &str,
    var_bindings: &HashMap<String, Vec<String>>,
) -> Vec<String> {
    let Some(em) = expr.and_then(Val::as_map) else {
        return Vec::new();
    };
    let Some(Val::List(refs)) = map_get(em, "references") else {
        return Vec::new();
    };
    let mut out = Vec::new();
    let mut push_unique = |tok: String| {
        if !out.contains(&tok) {
            out.push(tok);
        }
    };
    for r in refs {
        let Some(rs) = r.as_str() else {
            push_unique(nonres_ref_token(&r.py_repr(), mod_prefix));
            continue;
        };
        let s = rs.trim();
        if s.is_empty() {
            push_unique(nonres_ref_token(&r.py_repr(), mod_prefix));
            continue;
        }
        let parts = split_tf_addr_segments(s);
        if let Some(ref ps) = parts {
            if ps[0] == "var" && ps.len() == 2 && !ps[1].contains('[') {
                if let Some(bound) = var_bindings.get(&ps[1]) {
                    for b in bound {
                        push_unique(b.clone());
                    }
                } else {
                    push_unique(nonres_ref_token(s, mod_prefix));
                }
                continue;
            }
        }
        push_unique(extract_tf_ref_resource_addr(r, mod_prefix));
    }
    out
}

fn collect_tf_config_refs(
    module: &[(String, Val)],
    mod_prefix: &str,
    var_bindings: &HashMap<String, Vec<String>>,
    out: &mut HashMap<(String, String), Vec<String>>,
) {
    if let Some(Val::List(resources)) = map_get(module, "resources") {
        for r_val in resources {
            let Some(res) = r_val.as_map() else {
                continue;
            };
            if matches!(map_get(res, "mode"), Some(Val::Str(m)) if m == "data") {
                continue;
            }
            let raw_addr = match map_get(res, "address") {
                Some(Val::Str(a)) if !a.is_empty() => a.clone(),
                _ => match (
                    map_get(res, "type").and_then(Val::as_str),
                    map_get(res, "name").and_then(Val::as_str),
                ) {
                    (Some(rt), Some(rn)) => format!("{rt}.{rn}"),
                    _ => continue,
                },
            };
            let full_addr = if mod_prefix.is_empty() || raw_addr.starts_with(&format!("{mod_prefix}.")) {
                raw_addr
            } else {
                format!("{mod_prefix}.{raw_addr}")
            };
            let Some(exprs) = map_get(res, "expressions").and_then(Val::as_map) else {
                continue;
            };
            for field in [
                "security_group_id",
                "vpc_security_group_ids",
                "security_groups",
                "security_group_ids",
                "resource_group_name",
                "network_security_group_name",
                "network_security_group_id",
                "network_interface_id",
                "network_interface_ids",
                "delegated_subnet_id",
                "vpc_id",
                "subnet_id",
                "subnet_ids",
                "subnets",
                "network",
                "subnetwork",
            ] {
                let resolved = resolve_tf_expr_refs(map_get(exprs, field), mod_prefix, var_bindings);
                if !resolved.is_empty() {
                    out.entry((full_addr.clone(), field.to_string()))
                        .or_default()
                        .extend(resolved);
                }
            }
            for &(blk_field, sub_field) in &[
                ("network_configuration", "security_groups"),
                ("network_configuration", "subnets"),
                ("network_interfaces", "security_groups"),
                ("network_interfaces", "network_interface_id"),
                ("network_interfaces", "subnet_id"),
                ("network_interface", "network_interface_id"),
                ("network_interface", "network"),
                ("network_interface", "subnetwork"),
                ("vpc_config", "security_group_ids"),
                ("vpc_config", "vpc_id"),
                ("vpc_config", "subnet_ids"),
                ("vpc_options", "security_group_ids"),
                ("vpc_options", "subnet_ids"),
                ("broker_node_group_info", "security_groups"),
                ("broker_node_group_info", "client_subnets"),
                ("ip_configuration", "private_network"),
                ("ip_configuration", "subnet_id"),
            ] {
                for blk_expr in as_dict_list(map_get(exprs, blk_field)) {
                    let resolved = resolve_tf_expr_refs(map_get(blk_expr, sub_field), mod_prefix, var_bindings);
                    if !resolved.is_empty() {
                        out.entry((full_addr.clone(), sub_field.to_string()))
                            .or_default()
                            .extend(resolved);
                    }
                }
            }
            for set_expr in as_dict_list(map_get(exprs, "settings")) {
                for ip_expr in as_dict_list(map_get(set_expr, "ip_configuration")) {
                    let resolved = resolve_tf_expr_refs(
                        map_get(ip_expr, "private_network"),
                        mod_prefix,
                        var_bindings,
                    );
                    if !resolved.is_empty() {
                        out.entry((full_addr.clone(), "private_network".to_string()))
                            .or_default()
                            .extend(resolved);
                    }
                }
            }
        }
    }

    if let Some(Val::Map(module_calls)) = map_get(module, "module_calls") {
        for (call_name, call_val) in module_calls {
            let Some(call_obj) = call_val.as_map() else {
                continue;
            };
            let Some(child_mod) = map_get(call_obj, "module").and_then(Val::as_map) else {
                continue;
            };
            let child_prefix = if mod_prefix.is_empty() {
                format!("module.{call_name}")
            } else {
                format!("{mod_prefix}.module.{call_name}")
            };
            let mut child_bindings: HashMap<String, Vec<String>> = HashMap::new();
            if let Some(call_exprs) = map_get(call_obj, "expressions").and_then(Val::as_map) {
                for (vname, vexpr) in call_exprs {
                    let resolved_var = resolve_tf_expr_refs(Some(vexpr), mod_prefix, var_bindings);
                    if !resolved_var.is_empty() {
                        child_bindings.insert(vname.clone(), resolved_var);
                    }
                }
            }
            collect_tf_config_refs(child_mod, &child_prefix, &child_bindings, out);
        }
    }
}

fn collect_tf_resources(
    module: &[(String, Val)],
    prefix: &str,
) -> Result<Vec<(String, Vec<(String, Val)>)>, ConfigExtractError> {
    let mut out = Vec::new();
    let res_list: &[Val] = match map_get(module, "resources") {
        None => &[],
        Some(v) if !v.is_truthy() => &[],
        Some(Val::List(l)) => l.as_slice(),
        Some(_) => {
            return Err(ConfigExtractError::new(
                "Terraform plan `resources` must be a list",
            ));
        }
    };
    for r_val in res_list {
        let Some(res) = r_val.as_map() else {
            return Err(ConfigExtractError::new(
                "Terraform plan resource entry must be a JSON object",
            ));
        };
        if matches!(map_get(res, "mode"), Some(Val::Str(m)) if m == "data") {
            continue;
        }
        out.push((prefix.to_string(), res.to_vec()));
    }

    let child_list: &[Val] = match map_get(module, "child_modules") {
        None => &[],
        Some(v) if !v.is_truthy() => &[],
        Some(Val::List(l)) => l.as_slice(),
        Some(_) => {
            return Err(ConfigExtractError::new(
                "Terraform plan `child_modules` must be a list",
            ));
        }
    };
    for (idx, c_val) in child_list.iter().enumerate() {
        let Some(child) = c_val.as_map() else {
            return Err(ConfigExtractError::new(
                "Terraform plan `child_modules` entry must be a JSON object",
            ));
        };
        let addr_opt = map_get(child, "address").filter(|v| !matches!(v, Val::Null));
        let child_prefix = if let Some(addr_v) = addr_opt {
            let addr_s = addr_v.str_or_empty();
            validate_raw_name(&addr_s, "Terraform module address")?;
            if let Some(s) = addr_v.as_str() {
                if !s.is_empty() {
                    s.strip_prefix("module.").unwrap_or(s).to_string()
                } else {
                    format!("mod_{idx}")
                }
            } else {
                format!("mod_{idx}")
            }
        } else {
            format!("mod_{idx}")
        };
        let full_prefix = if prefix.is_empty() {
            child_prefix
        } else {
            format!("{prefix}_{child_prefix}")
        };
        out.extend(collect_tf_resources(child, &full_prefix)?);
    }
    Ok(out)
}

fn parse_port_int(val: Option<&Val>) -> Option<i64> {
    let v = val?;
    if let Some(n) = v.as_int_strict() {
        return i64::try_from(n).ok();
    }
    if let Some(s) = v.as_str() {
        let st = s.trim();
        if is_valid_int_str(st) {
            return st.parse::<i64>().ok();
        }
    }
    None
}

fn port_range_includes_db(from_port: Option<&Val>, to_port: Option<&Val>) -> bool {
    let fp = parse_port_int(from_port);
    let tp = parse_port_int(to_port);
    match (fp, tp) {
        (None, _) | (_, None) => true,
        (Some(0), Some(0)) => true,
        (Some(-1), _) | (_, Some(-1)) => true,
        (Some(a), Some(b)) => {
            let lo = a.min(b);
            let hi = a.max(b);
            DB_PORTS.iter().any(|&p| lo <= p && p <= hi)
        }
    }
}

fn rule_cidrs(rule: &[(String, Val)]) -> Result<Vec<String>, ConfigExtractError> {
    let mut cidrs = Vec::new();
    for key in ["cidr_blocks", "ipv6_cidr_blocks"] {
        let Some(vals) = map_get(rule, key) else {
            continue;
        };
        if matches!(vals, Val::Null) {
            continue;
        }
        let Some(list) = vals.as_list() else {
            return Err(ConfigExtractError::new(format!(
                "security group `{key}` must be a list, got {}",
                vals.py_type_name()
            )));
        };
        for v in list {
            let Some(vs) = v.as_str() else {
                return Err(ConfigExtractError::new(format!(
                    "security group `{key}` entry must be a string, got {}",
                    v.py_type_name()
                )));
            };
            let s = vs.trim();
            if s.is_empty() {
                return Err(ConfigExtractError::new(format!(
                    "security group `{key}` entry cannot be empty"
                )));
            }
            cidrs.push(s.to_string());
        }
    }
    Ok(cidrs)
}

fn reject_aws_ingress_prefix_lists(
    rule: &[(String, Val)],
    context: &str,
) -> Result<(), ConfigExtractError> {
    if let Some(pl_ids) = map_get(rule, "prefix_list_ids").filter(|v| !matches!(v, Val::Null)) {
        let Some(list) = pl_ids.as_list() else {
            return Err(ConfigExtractError::new(format!(
                "{context} `prefix_list_ids` must be a list, got {}",
                pl_ids.py_type_name()
            )));
        };
        if !list.is_empty() {
            return Err(ConfigExtractError::new(format!(
                "{context} uses non-empty `prefix_list_ids` ({}): AWS prefix lists are opaque in static plan extraction (fail-closed)",
                pl_ids.py_repr()
            )));
        }
    }
    if let Some(pl_id) = map_get(rule, "prefix_list_id").filter(|v| !matches!(v, Val::Null)) {
        let Some(s) = pl_id.as_str() else {
            return Err(ConfigExtractError::new(format!(
                "{context} `prefix_list_id` must be a string, got {}",
                pl_id.py_type_name()
            )));
        };
        if !s.is_empty() {
            let stripped = s.trim();
            if stripped.is_empty() {
                return Err(ConfigExtractError::new(format!(
                    "{context} `prefix_list_id` cannot be whitespace-only"
                )));
            }
            return Err(ConfigExtractError::new(format!(
                "{context} uses `prefix_list_id` ({}): AWS prefix lists are opaque in static plan extraction (fail-closed)",
                py_repr(stripped)
            )));
        }
    }
    Ok(())
}

fn tf_sg_rule_touches_db(rule: &[(String, Val)]) -> bool {
    let proto_raw = map_get(rule, "protocol")
        .filter(|v| !matches!(v, Val::Null))
        .or_else(|| map_get(rule, "ip_protocol").filter(|v| !matches!(v, Val::Null)));
    let proto = proto_raw
        .map(|v| v.str_or_empty().trim().to_ascii_lowercase())
        .unwrap_or_default();
    if matches!(proto.as_str(), "-1" | "all" | "*" | "any") {
        return true;
    }
    port_range_includes_db(map_get(rule, "from_port"), map_get(rule, "to_port"))
}

fn port_spec_includes_db(port_spec: &Val) -> bool {
    if let Some(n) = port_spec.as_int_strict() {
        return i64::try_from(n).is_ok_and(|p| DB_PORTS.contains(&p));
    }
    if let Some(s) = port_spec.as_str() {
        let ps = s.trim();
        if matches!(ps.to_ascii_lowercase().as_str(), "*" | "any" | "all" | "") {
            return true;
        }
        if let Some((a, b)) = ps.split_once('-') {
            let a_s = a.trim();
            let b_s = b.trim();
            if !a_s.is_empty()
                && !b_s.is_empty()
                && a_s.bytes().all(|c| c.is_ascii_digit())
                && b_s.bytes().all(|c| c.is_ascii_digit())
            {
                if let (Ok(ai), Ok(bi)) = (a_s.parse::<i64>(), b_s.parse::<i64>()) {
                    let lo = ai.min(bi);
                    let hi = ai.max(bi);
                    return DB_PORTS.iter().any(|&p| lo <= p && p <= hi);
                }
            }
            return true;
        }
        if !ps.is_empty() && ps.bytes().all(|c| c.is_ascii_digit()) {
            return ps.parse::<i64>().is_ok_and(|p| DB_PORTS.contains(&p));
        }
        return true;
    }
    if let Some(list) = port_spec.as_list() {
        if list.is_empty() {
            return true;
        }
        return list.iter().any(port_spec_includes_db);
    }
    true
}

fn azure_rule_touches_db(rule: &[(String, Val)]) -> bool {
    let proto = map_get(rule, "protocol")
        .filter(|v| v.is_truthy())
        .map(|v| v.str_or_empty().trim().to_ascii_lowercase())
        .unwrap_or_default();
    if matches!(proto.as_str(), "any" | "all" | "-1") {
        return true;
    }
    let dpr = map_get(rule, "destination_port_range");
    let dprs = map_get(rule, "destination_port_ranges");
    let has_dpr = match dpr {
        None | Some(Val::Null) => false,
        Some(Val::Str(s)) => !s.trim().is_empty(),
        Some(_) => true,
    };
    let has_dprs = matches!(dprs, Some(Val::List(l)) if !l.is_empty());
    if !has_dpr && !has_dprs {
        return true;
    }
    if has_dpr && dpr.is_some_and(port_spec_includes_db) {
        return true;
    }
    if dprs.is_some_and(|v| !matches!(v, Val::Null) && v.as_list().is_none()) {
        return true;
    }
    if has_dprs && dprs.is_some_and(port_spec_includes_db) {
        return true;
    }
    false
}

fn extract_azure_nsg_rule(
    rule: &[(String, Val)],
) -> Result<(bool, bool, Vec<String>), ConfigExtractError> {
    let raw_dir = map_get(rule, "direction");
    let direction = match raw_dir.and_then(Val::as_str) {
        Some(s) => {
            let d = s.trim().to_ascii_lowercase();
            if d != "inbound" && d != "outbound" {
                return Err(ConfigExtractError::new(format!(
                    "Azure NSG rule `direction` must be 'Inbound' or 'Outbound', got {}",
                    raw_dir.map_or_else(|| "None".to_string(), Val::py_repr)
                )));
            }
            d
        }
        None => {
            return Err(ConfigExtractError::new(format!(
                "Azure NSG rule `direction` must be 'Inbound' or 'Outbound', got {}",
                raw_dir.map_or_else(|| "None".to_string(), Val::py_repr)
            )));
        }
    };
    let raw_acc = map_get(rule, "access");
    let access = match raw_acc.and_then(Val::as_str) {
        Some(s) => {
            let a = s.trim().to_ascii_lowercase();
            if a != "allow" && a != "deny" {
                return Err(ConfigExtractError::new(format!(
                    "Azure NSG rule `access` must be 'Allow' or 'Deny', got {}",
                    raw_acc.map_or_else(|| "None".to_string(), Val::py_repr)
                )));
            }
            a
        }
        None => {
            return Err(ConfigExtractError::new(format!(
                "Azure NSG rule `access` must be 'Allow' or 'Deny', got {}",
                raw_acc.map_or_else(|| "None".to_string(), Val::py_repr)
            )));
        }
    };
    if direction != "inbound" || access != "allow" {
        return Ok((false, false, Vec::new()));
    }

    let mut prefixes: Vec<String> = Vec::new();
    if let Some(sap) = map_get(rule, "source_address_prefix").filter(|v| !matches!(v, Val::Null)) {
        let Some(s) = sap.as_str() else {
            return Err(ConfigExtractError::new(format!(
                "Azure NSG `source_address_prefix` must be a string, got {}",
                sap.py_type_name()
            )));
        };
        let st = s.trim();
        if !st.is_empty() {
            prefixes.push(st.to_string());
        }
    }
    if let Some(saps) = map_get(rule, "source_address_prefixes").filter(|v| !matches!(v, Val::Null)) {
        let Some(list) = saps.as_list() else {
            return Err(ConfigExtractError::new(format!(
                "Azure NSG `source_address_prefixes` must be a list, got {}",
                saps.py_type_name()
            )));
        };
        for item in list {
            let Some(s) = item.as_str() else {
                return Err(ConfigExtractError::new(format!(
                    "Azure NSG `source_address_prefixes` entries must be strings, got {}",
                    item.py_type_name()
                )));
            };
            let st = s.trim();
            if st.is_empty() {
                return Err(ConfigExtractError::new(
                    "Azure NSG `source_address_prefixes` entries cannot be empty",
                ));
            }
            prefixes.push(st.to_string());
        }
    }

    let asgs = map_get(rule, "source_application_security_group_ids").filter(|v| !matches!(v, Val::Null));
    if let Some(a) = asgs {
        if a.as_list().is_none() {
            return Err(ConfigExtractError::new(format!(
                "Azure NSG `source_application_security_group_ids` must be a list, got {}",
                a.py_type_name()
            )));
        }
    }
    if prefixes.is_empty() {
        return Err(ConfigExtractError::new(
            "Azure NSG Inbound Allow rule is missing `source_address_prefix` / `source_address_prefixes` (fail-closed)",
        ));
    }
    if asgs.is_some_and(|a| a.is_truthy()) {
        return Err(ConfigExtractError::new(
            "Azure NSG Inbound Allow rule uses unmodeled `source_application_security_group_ids` (fail-closed)",
        ));
    }

    let p_vals: Vec<Val> = prefixes.iter().map(|s| Val::Str(s.clone())).collect();
    let (saw_wild, v4, v6) = parse_cidr_entries(Some(&p_vals), true)?;
    let cidr_prefixes: Vec<String> = prefixes
        .into_iter()
        .filter(|p| !is_azure_non_cidr_prefix(&p.to_ascii_lowercase()))
        .collect();
    let touches_db = azure_rule_touches_db(rule);
    Ok((saw_wild || nets_cover_all(&v4, &v6), touches_db, cidr_prefixes))
}

fn canonical_gcp_segment(
    raw_val: Option<&Val>,
    collection: &str,
    default: &str,
) -> Result<String, ConfigExtractError> {
    let Some(rv) = raw_val.filter(|v| !matches!(v, Val::Null)) else {
        return Ok(default.to_string());
    };
    let Some(raw_s) = rv.as_str() else {
        return Err(ConfigExtractError::new(format!(
            "GCP `{collection}` identifier must be a string, got {}",
            rv.py_type_name()
        )));
    };
    let mut s = raw_s.trim();
    if s.is_empty() {
        return Ok(default.to_string());
    }
    s = s.split('?').next().unwrap_or(s).trim_end_matches('/');
    let marker = format!("/{collection}/");
    if let Some(pos) = s.rfind(&marker) {
        let after = &s[pos + marker.len()..];
        let tail = after.split('/').next().unwrap_or(after).trim();
        if !tail.is_empty() {
            return Ok(tail.to_string());
        }
    } else if let Some(rest) = s.strip_prefix(&format!("{collection}/")) {
        let tail = rest.split('/').next().unwrap_or(rest).trim();
        if !tail.is_empty() {
            return Ok(tail.to_string());
        }
    }
    Ok(s.to_string())
}

fn canonical_gcp_network(raw_net: Option<&Val>) -> Result<String, ConfigExtractError> {
    canonical_gcp_segment(raw_net, "networks", "default")
}

fn tf_check_firewall_ports(ports: Option<&Val>, proto: Option<&Val>) -> bool {
    if let Some(Val::Str(p)) = proto {
        if matches!(p.trim().to_ascii_lowercase().as_str(), "all" | "-1" | "any" | "*") {
            return true;
        }
    }
    let Some(Val::List(plist)) = ports else {
        return true;
    };
    if plist.is_empty() {
        return true;
    }
    plist.iter().any(port_spec_includes_db)
}

fn parse_azure_arm_nsg_rg_name(raw_id: &str) -> Option<(String, String)> {
    let s = raw_id.trim().trim_end_matches('/');
    let low = s.to_ascii_lowercase();
    let needle = "/providers/microsoft.network/networksecuritygroups/";
    let prov_idx = low.rfind(needle)?;
    let before = &low[..prov_idx];
    let rg_marker = "/resourcegroups/";
    let rg_start = before.rfind(rg_marker)? + rg_marker.len();
    if rg_start == prov_idx || before[rg_start..prov_idx].contains('/') {
        return None;
    }
    let rg_part = s[rg_start..prov_idx].trim().to_ascii_lowercase();
    let tail = &s[prov_idx + needle.len()..];
    if tail.is_empty() || tail.contains('/') || tail.contains('?') || tail.contains('#') {
        return None;
    }
    let name_part = tail.trim().to_ascii_lowercase();
    if rg_part.is_empty() || name_part.is_empty() {
        return None;
    }
    Some((rg_part, name_part))
}

// =========================================================================
// Main extract_terraform Implementation
// =========================================================================

struct TfContext {
    config_refs: HashMap<(String, String), Vec<String>>,
    rc_after_by_addr: HashMap<String, Vec<(String, Val)>>,
    rc_unknown_fields_by_addr: HashMap<String, HashSet<String>>,
    vpc_canon_set: HashSet<String>,
    vpc_base_to_canons: HashMap<String, Vec<String>>,
    vpc_canonical_by_id: HashMap<String, String>,
    gcp_net_canon_set: HashSet<String>,
    gcp_net_base_to_canons: HashMap<String, Vec<String>>,
    gcp_net_by_canon: HashMap<String, String>,
    az_rg_canon_set: HashSet<String>,
    az_rg_base_to_canons: HashMap<String, Vec<String>>,
    az_rg_name_by_canon: HashMap<String, String>,
    aws_subnet_canon_set: HashSet<String>,
    aws_subnet_base_to_canons: HashMap<String, Vec<String>>,
    subnet_vpc_by_key: HashMap<String, String>,
    gcp_subnet_canon_set: HashSet<String>,
    gcp_subnet_base_to_canons: HashMap<String, Vec<String>>,
    gcp_subnet_to_net: HashMap<String, String>,
    subnet_group_vpc: HashMap<String, String>,
    sg_canon_set: HashSet<String>,
    sg_base_to_canons: HashMap<String, Vec<String>>,
    sg_canonical_by_id: HashMap<String, String>,
    sg_canonical_by_id_lower: HashMap<String, String>,
    sg_by_name: HashMap<String, Vec<(String, Option<String>)>>,
    eni_canon_set: HashSet<String>,
    eni_base_to_canons: HashMap<String, Vec<String>>,
    eni_canonical_by_id: HashMap<String, String>,
    eni_canonical_by_id_lower: HashMap<String, String>,
    eni_vpc_by_canon: HashMap<String, Option<String>>,
    eni_sgs: HashMap<String, BTreeSet<String>>,
    nsg_canon_set: HashSet<String>,
    nsg_base_to_canons: HashMap<String, Vec<String>>,
    nsg_canonical_by_id: HashMap<String, String>,
    nsg_rg_name_by_canon: HashMap<String, (String, String)>,
    nsg_canonical_by_rg_name: HashMap<(String, String), String>,
    nsg_canons_by_name_lower: HashMap<String, Vec<(String, String)>>,
    az_subnet_canon_set: HashSet<String>,
    az_subnet_base_to_canons: HashMap<String, Vec<String>>,
    az_subnet_canonical_by_id: HashMap<String, String>,
    az_nic_canon_set: HashSet<String>,
    az_nic_base_to_canons: HashMap<String, Vec<String>>,
    az_nic_canonical_by_id: HashMap<String, String>,
}

impl TfContext {
    fn res_canon_addr(prefix: &str, res: &[(String, Val)]) -> String {
        if let Some(Val::Str(addr)) = map_get(res, "address") {
            let t = addr.trim();
            if !t.is_empty() {
                return t.to_string();
            }
        }
        let rt = map_get(res, "type")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        let rn = map_get(res, "name")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        let base = if !rt.is_empty() && !rn.is_empty() {
            format!("{rt}.{rn}")
        } else if !rn.is_empty() {
            rn
        } else {
            rt
        };
        if prefix.is_empty() {
            base
        } else {
            format!("module.{prefix}.{base}")
        }
    }

    fn lookup_cfg_refs(&self, res: &[(String, Val)], field: &str) -> Vec<String> {
        let addr = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        if addr.is_empty() {
            return Vec::new();
        }
        let base_addr = strip_tf_index_brackets(&addr);
        let keys: Vec<String> = if base_addr != addr {
            vec![addr, base_addr]
        } else {
            vec![addr]
        };
        let mut out_refs = Vec::new();
        for a_key in keys {
            if let Some(refs) = self.config_refs.get(&(a_key, field.to_string())) {
                for r in refs {
                    if !out_refs.contains(r) {
                        out_refs.push(r.clone());
                    }
                }
            }
        }
        out_refs
    }

    fn effective_values(&self, res: &[(String, Val)]) -> Result<Vec<(String, Val)>, ConfigExtractError> {
        let raw_vals_list: &[(String, Val)] = match map_get(res, "values") {
            None => &[],
            Some(v) if !v.is_truthy() => &[],
            Some(Val::Map(m)) => m.as_slice(),
            Some(_) => {
                let lbl = map_get(res, "address")
                    .or_else(|| map_get(res, "name"))
                    .map_or_else(|| "None".to_string(), Val::py_repr);
                return Err(ConfigExtractError::new(format!(
                    "Terraform resource {lbl} `values` must be a JSON object"
                )));
            }
        };
        let mut merged: Vec<(String, Val)> = raw_vals_list.to_vec();
        if let Some(Val::Str(addr)) = map_get(res, "address") {
            if let Some(after_map) = self.rc_after_by_addr.get(addr.as_str()) {
                for (k, av) in after_map {
                    if let Some(pos) = merged.iter().position(|(mk, _)| mk == k) {
                        let cur = &merged[pos].1;
                        if matches!(cur, Val::Null) {
                            merged[pos].1 = av.clone();
                        } else if matches!(cur, Val::Str(s) if s.is_empty())
                            && matches!(av, Val::Str(avs) if !avs.is_empty())
                        {
                            merged[pos].1 = av.clone();
                        } else if (k == "ingress" || k == "security_rule")
                            && cur.as_list().is_some()
                            && av.as_list().is_some()
                        {
                            let mut combined = cur.as_list().unwrap().to_vec();
                            for item in av.as_list().unwrap() {
                                if !combined.contains(item) {
                                    combined.push(item.clone());
                                }
                            }
                            merged[pos].1 = Val::List(combined);
                        } else if let (Some(cl), Some(al)) = (cur.as_list(), av.as_list()) {
                            if al.len() > cl.len() {
                                merged[pos].1 = av.clone();
                            }
                        } else if let (Some(cm), Some(am)) = (cur.as_map(), av.as_map()) {
                            if cm.is_empty() && !am.is_empty() {
                                merged[pos].1 = av.clone();
                            }
                        }
                    } else {
                        merged.push((k.clone(), av.clone()));
                    }
                }
            }
        }
        Ok(merged)
    }

    fn is_rc_unknown(&self, res: &[(String, Val)], field: &str) -> bool {
        let addr_s = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        !addr_s.is_empty()
            && self
                .rc_unknown_fields_by_addr
                .get(&addr_s)
                .is_some_and(|s| s.contains(field))
    }

    fn resolve_single_cfg_ref(
        &self,
        cfg_refs: &[String],
        canon_set: &HashSet<String>,
        base_to_canons: &HashMap<String, Vec<String>>,
        res_label: &str,
        field_label: &str,
        target_label: &str,
    ) -> Result<String, ConfigExtractError> {
        let mut candidates: Vec<String> = Vec::new();
        for r in cfg_refs {
            if canon_set.contains(r.as_str()) {
                if !candidates.contains(r) {
                    candidates.push(r.clone());
                }
            } else if let Some(list) = base_to_canons.get(r.as_str()) {
                for c in list {
                    if !candidates.contains(c) {
                        candidates.push(c.clone());
                    }
                }
            } else {
                return Err(ConfigExtractError::new(format!(
                    "Terraform resource {} `{field_label}` references unresolved or non-target {target_label} {} in `configuration` (fail-closed)",
                    py_repr(res_label),
                    py_repr(r)
                )));
            }
        }
        if candidates.len() > 1 {
            return Err(ConfigExtractError::new(format!(
                "Terraform resource {} `{field_label}` has ambiguous references matching multiple {target_label}s {} (fail-closed)",
                py_repr(res_label),
                py_repr_list(&candidates)
            )));
        }
        if candidates.len() == 1 {
            return Ok(candidates.into_iter().next().unwrap());
        }
        Err(ConfigExtractError::new(format!(
            "Terraform resource {} is missing or has unresolved `{field_label}` (fail-closed)",
            py_repr(res_label)
        )))
    }

    fn resolve_multi_cfg_refs(
        &self,
        cfg_refs: &[String],
        canon_set: &HashSet<String>,
        base_to_canons: &HashMap<String, Vec<String>>,
        res_label: &str,
        field_label: &str,
        target_label: &str,
    ) -> Result<Vec<String>, ConfigExtractError> {
        let mut candidates: Vec<String> = Vec::new();
        for r in cfg_refs {
            if canon_set.contains(r.as_str()) {
                if !candidates.contains(r) {
                    candidates.push(r.clone());
                }
            } else if let Some(list) = base_to_canons.get(r.as_str()) {
                for c in list {
                    if !candidates.contains(c) {
                        candidates.push(c.clone());
                    }
                }
            } else {
                return Err(ConfigExtractError::new(format!(
                    "Terraform resource {} `{field_label}` references unresolved or non-target {target_label} {} in `configuration` (fail-closed)",
                    py_repr(res_label),
                    py_repr(r)
                )));
            }
        }
        if candidates.is_empty() {
            return Err(ConfigExtractError::new(format!(
                "Terraform resource {} `{field_label}` has unresolved expression reference {} (fail-closed)",
                py_repr(res_label),
                py_repr_list(cfg_refs)
            )));
        }
        Ok(candidates)
    }

    fn lookup_vpc_literal(&self, raw_vpc_str: &str) -> String {
        let sv = raw_vpc_str.trim();
        if let Some(c) = self.vpc_canonical_by_id.get(sv) {
            return c.clone();
        }
        let low = sv.to_ascii_lowercase();
        if let Some(c) = self.vpc_canonical_by_id.get(&low) {
            return c.clone();
        }
        if low.starts_with("vpc-") {
            low
        } else {
            sv.to_string()
        }
    }

    fn resolve_gcp_cfg_network(
        &self,
        res: &[(String, Val)],
        res_label: &str,
    ) -> Result<String, ConfigExtractError> {
        let cfg_net_refs = self.lookup_cfg_refs(res, "network");
        if cfg_net_refs.is_empty() {
            return Ok("default".to_string());
        }
        let net_canon = self.resolve_single_cfg_ref(
            &cfg_net_refs,
            &self.gcp_net_canon_set,
            &self.gcp_net_base_to_canons,
            res_label,
            "network",
            "GCP network",
        )?;
        Ok(self.gcp_net_by_canon[&net_canon].clone())
    }

    fn infer_aws_resource_vpc(
        &self,
        res: &[(String, Val)],
        eff: &[(String, Val)],
    ) -> Result<Option<String>, ConfigExtractError> {
        let res_label = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .or_else(|| map_get(res, "name").filter(|v| v.is_truthy()))
            .or_else(|| map_get(res, "type").filter(|v| v.is_truthy()))
            .map(Val::str_or_empty)
            .unwrap_or_else(|| "<resource>".to_string());

        if let Some(Val::Str(raw_vpc)) = map_get(eff, "vpc_id") {
            if !raw_vpc.trim().is_empty() && !self.is_rc_unknown(res, "vpc_id") {
                return Ok(Some(self.lookup_vpc_literal(raw_vpc)));
            }
        }
        for blk_k in ["vpc_config", "vpc_options"] {
            for blk in as_dict_list(map_get(eff, blk_k)) {
                if let Some(Val::Str(bv)) = map_get(blk, "vpc_id") {
                    if !bv.trim().is_empty() {
                        return Ok(Some(self.lookup_vpc_literal(bv)));
                    }
                }
            }
        }
        let cfg_vpc_refs = self.lookup_cfg_refs(res, "vpc_id");
        if !cfg_vpc_refs.is_empty() {
            return Ok(Some(self.resolve_single_cfg_ref(
                &cfg_vpc_refs,
                &self.vpc_canon_set,
                &self.vpc_base_to_canons,
                &res_label,
                "vpc_id",
                "AWS VPC",
            )?));
        }

        let mut sub_candidates: Vec<String> = Vec::new();
        let mut has_concrete_single_sub = false;
        if let Some(Val::Str(raw_sid)) = map_get(eff, "subnet_id") {
            let t = raw_sid.trim().trim_end_matches('/');
            if !t.is_empty() && !self.is_rc_unknown(res, "subnet_id") {
                sub_candidates.push(t.to_string());
                has_concrete_single_sub = true;
            }
        }
        let mut concrete_list_fields: HashSet<&str> = HashSet::new();
        for list_k in ["subnet_ids", "subnets"] {
            if !self.is_rc_unknown(res, list_k) {
                if let Some(Val::List(sl)) = map_get(eff, list_k) {
                    concrete_list_fields.insert(list_k);
                    for x in sl {
                        if let Some(xs) = x.as_str() {
                            let t = xs.trim().trim_end_matches('/');
                            if !t.is_empty() {
                                sub_candidates.push(t.to_string());
                            }
                        }
                    }
                }
            }
        }
        let mut missing_nested_sub_fields: HashSet<&str> = HashSet::new();
        for &(blk_k, sub_k) in &[
            ("network_configuration", "subnets"),
            ("network_interfaces", "subnet_id"),
            ("vpc_config", "subnet_ids"),
            ("vpc_options", "subnet_ids"),
            ("broker_node_group_info", "client_subnets"),
        ] {
            for blk in as_dict_list(map_get(eff, blk_k)) {
                match map_get(blk, sub_k) {
                    Some(Val::Str(sv_s)) => {
                        let t = sv_s.trim().trim_end_matches('/');
                        if !t.is_empty() {
                            sub_candidates.push(t.to_string());
                            if sub_k == "subnet_id" {
                                has_concrete_single_sub = true;
                            }
                        }
                    }
                    Some(Val::List(sl)) => {
                        concrete_list_fields.insert(sub_k);
                        for x in sl {
                            if let Some(xs) = x.as_str() {
                                let t = xs.trim().trim_end_matches('/');
                                if !t.is_empty() {
                                    sub_candidates.push(t.to_string());
                                }
                            }
                        }
                    }
                    None | Some(Val::Null) => {
                        missing_nested_sub_fields.insert(sub_k);
                    }
                    _ => {}
                }
            }
        }
        if !has_concrete_single_sub
            || missing_nested_sub_fields.contains("subnet_id")
            || self.is_rc_unknown(res, "subnet_id")
        {
            let cfg_single_sub = self.lookup_cfg_refs(res, "subnet_id");
            if !cfg_single_sub.is_empty() {
                sub_candidates.push(self.resolve_single_cfg_ref(
                    &cfg_single_sub,
                    &self.aws_subnet_canon_set,
                    &self.aws_subnet_base_to_canons,
                    &res_label,
                    "subnet_id",
                    "AWS subnet",
                )?);
            }
        }
        for cfg_f in ["subnet_ids", "subnets", "client_subnets"] {
            if !concrete_list_fields.contains(cfg_f)
                || missing_nested_sub_fields.contains(cfg_f)
                || self.is_rc_unknown(res, cfg_f)
            {
                let cfg_list_subs = self.lookup_cfg_refs(res, cfg_f);
                if !cfg_list_subs.is_empty() {
                    sub_candidates.extend(self.resolve_multi_cfg_refs(
                        &cfg_list_subs,
                        &self.aws_subnet_canon_set,
                        &self.aws_subnet_base_to_canons,
                        &res_label,
                        cfg_f,
                        "AWS subnet",
                    )?);
                }
            }
        }

        let mut sub_vpcs: BTreeSet<String> = BTreeSet::new();
        let mut all_subs_have_vpc = !sub_candidates.is_empty();
        for s in &sub_candidates {
            if let Some(mv) = self
                .subnet_vpc_by_key
                .get(s.as_str())
                .or_else(|| self.subnet_vpc_by_key.get(&s.to_ascii_lowercase()))
            {
                sub_vpcs.insert(mv.clone());
            } else {
                all_subs_have_vpc = false;
            }
        }
        if all_subs_have_vpc && sub_vpcs.len() == 1 {
            return Ok(sub_vpcs.into_iter().next());
        }
        for grp_k in [
            "db_subnet_group_name",
            "cache_subnet_group_name",
            "cluster_subnet_group_name",
            "subnet_group_name",
        ] {
            if let Some(Val::Str(gv)) = map_get(eff, grp_k) {
                if let Some(vpc) = self.subnet_group_vpc.get(gv.trim()) {
                    return Ok(Some(vpc.clone()));
                }
            }
        }
        Ok(None)
    }

    fn resolve_az_rg_norm(
        &self,
        res: &[(String, Val)],
        eff: &[(String, Val)],
        res_label: &str,
    ) -> Result<String, ConfigExtractError> {
        if let Some(raw_rg) = map_get(eff, "resource_group_name").filter(|v| !matches!(v, Val::Null)) {
            if !self.is_rc_unknown(res, "resource_group_name") {
                let Some(s) = raw_rg.as_str() else {
                    return Err(ConfigExtractError::new(format!(
                        "Azure resource {} `resource_group_name` must be a string, got {}",
                        py_repr(res_label),
                        raw_rg.py_type_name()
                    )));
                };
                let t = s.trim();
                if !t.is_empty() {
                    return Ok(t.to_ascii_lowercase());
                }
            }
        }
        let cfg_rg_refs = self.lookup_cfg_refs(res, "resource_group_name");
        if !cfg_rg_refs.is_empty() {
            let rg_canon = self.resolve_single_cfg_ref(
                &cfg_rg_refs,
                &self.az_rg_canon_set,
                &self.az_rg_base_to_canons,
                res_label,
                "resource_group_name",
                "Azure resource group",
            )?;
            let rg_name = self.az_rg_name_by_canon.get(&rg_canon).map(String::as_str).unwrap_or("");
            if rg_name.is_empty() {
                return Err(ConfigExtractError::new(format!(
                    "Azure resource {} `resource_group_name` references resource group {} with unknown `name` (fail-closed)",
                    py_repr(res_label),
                    py_repr(&rg_canon)
                )));
            }
            return Ok(rg_name.to_string());
        }
        Ok(String::new())
    }

    fn resolve_rule_sg_keys(
        &self,
        res: &[(String, Val)],
        values: &[(String, Val)],
        rname: &str,
    ) -> Result<Vec<String>, ConfigExtractError> {
        let rule_label = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_else(|| rname.to_string());
        if let Some(raw_sg) = map_get(values, "security_group_id").filter(|v| !matches!(v, Val::Null)) {
            if !self.is_rc_unknown(res, "security_group_id") {
                let s = match raw_sg.as_str() {
                    Some(st) if !st.trim().is_empty() => st.trim(),
                    _ => {
                        return Err(ConfigExtractError::new(format!(
                            "Terraform resource {} `security_group_id` must be a non-empty string, got {} (fail-closed)",
                            py_repr(&rule_label),
                            raw_sg.py_repr()
                        )));
                    }
                };
                if let Some(c) = self.sg_canonical_by_id.get(s) {
                    return Ok(vec![c.clone()]);
                }
                if self.sg_canon_set.contains(s) {
                    return Ok(vec![s.to_string()]);
                }
                if let Some(canons) = self.sg_base_to_canons.get(s) {
                    if canons.len() != 1 {
                        return Err(ConfigExtractError::new(format!(
                            "Terraform resource {} `security_group_id` references ambiguous security group {} matching {} (fail-closed)",
                            py_repr(&rule_label),
                            py_repr(s),
                            py_repr_list(canons)
                        )));
                    }
                    return Ok(vec![canons[0].clone()]);
                }
                let s_low = s.to_ascii_lowercase();
                if let Some(c) = self.sg_canonical_by_id_lower.get(&s_low) {
                    return Ok(vec![c.clone()]);
                }
                return Ok(vec![s_low]);
            }
        }
        let cfg_refs = self.lookup_cfg_refs(res, "security_group_id");
        Ok(vec![self.resolve_single_cfg_ref(
            &cfg_refs,
            &self.sg_canon_set,
            &self.sg_base_to_canons,
            &rule_label,
            "security_group_id",
            "security group",
        )?])
    }

    fn resolve_attached_sg_string(
        &self,
        raw_ref: &Val,
        res_label: &str,
        field_label: &str,
        res_vpc: Option<&str>,
    ) -> Result<BTreeSet<String>, ConfigExtractError> {
        let s_ref = match raw_ref.as_str() {
            Some(s) if !s.trim().is_empty() => s.trim(),
            _ => {
                return Err(ConfigExtractError::new(format!(
                    "Terraform resource {} `{field_label}` contains invalid or empty security group reference {} (fail-closed)",
                    py_repr(res_label),
                    raw_ref.py_repr()
                )));
            }
        };
        if let Some(c) = self.sg_canonical_by_id.get(s_ref) {
            return Ok([c.clone()].into_iter().collect());
        }
        if self.sg_canon_set.contains(s_ref) {
            return Ok([s_ref.to_string()].into_iter().collect());
        }
        if let Some(canons) = self.sg_base_to_canons.get(s_ref) {
            return Ok(canons.iter().cloned().collect());
        }
        if let Some(candidates) = self.sg_by_name.get(s_ref) {
            if candidates.len() == 1 {
                let (ref canon, ref sg_vpc) = candidates[0];
                if let (Some(rv), Some(sv)) = (res_vpc, sg_vpc.as_deref()) {
                    if rv != sv {
                        return Err(ConfigExtractError::new(format!(
                            "Terraform resource {} (vpc_id={}) `{field_label}` references security group name {} in different VPC {} (fail-closed)",
                            py_repr(res_label),
                            py_repr(rv),
                            py_repr(s_ref),
                            py_repr(sv)
                        )));
                    }
                }
                return Ok([canon.clone()].into_iter().collect());
            }
            if let Some(rv) = res_vpc {
                let vpc_matches: Vec<&String> = candidates
                    .iter()
                    .filter(|(_, v)| v.as_deref() == Some(rv))
                    .map(|(c, _)| c)
                    .collect();
                let has_unknown_vpc = candidates.iter().any(|(_, v)| v.is_none());
                if vpc_matches.len() == 1 && !has_unknown_vpc {
                    return Ok([vpc_matches[0].clone()].into_iter().collect());
                }
            }
            return Err(ConfigExtractError::new(format!(
                "Terraform resource {} `{field_label}` references ambiguous security group name {} matching {} security groups in plan (fail-closed)",
                py_repr(res_label),
                py_repr(s_ref),
                candidates.len()
            )));
        }
        let s_low = s_ref.to_ascii_lowercase();
        if let Some(c) = self.sg_canonical_by_id_lower.get(&s_low) {
            return Ok([c.clone()].into_iter().collect());
        }
        Err(ConfigExtractError::new(format!(
            "Terraform resource {} `{field_label}` references unresolved security group {} not defined in plan (fail-closed)",
            py_repr(res_label),
            py_repr(s_ref)
        )))
    }

    fn resolve_eni_targets(
        &self,
        res: &[(String, Val)],
        raw_eni_id: Option<&Val>,
        field_label: &str,
        allow_cfg_fallback: bool,
    ) -> Result<BTreeSet<String>, ConfigExtractError> {
        let res_label = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .or_else(|| map_get(res, "name").filter(|v| v.is_truthy()))
            .or_else(|| map_get(res, "type").filter(|v| v.is_truthy()))
            .map(Val::str_or_empty)
            .unwrap_or_else(|| "<resource>".to_string());
        if let Some(raw_v) = raw_eni_id.filter(|v| !matches!(v, Val::Null)) {
            if !self.is_rc_unknown(res, "network_interface_id") {
                let s_eni = match raw_v.as_str() {
                    Some(s) if !s.trim().is_empty() => s.trim(),
                    _ => {
                        return Err(ConfigExtractError::new(format!(
                            "Terraform resource {} `{field_label}` must be a non-empty string, got {} (fail-closed)",
                            py_repr(&res_label),
                            raw_v.py_repr()
                        )));
                    }
                };
                if let Some(c) = self.eni_canonical_by_id.get(s_eni) {
                    return Ok([c.clone()].into_iter().collect());
                }
                if let Some(c) = self.eni_canonical_by_id_lower.get(&s_eni.to_ascii_lowercase()) {
                    return Ok([c.clone()].into_iter().collect());
                }
                if self.eni_canon_set.contains(s_eni) {
                    return Ok([s_eni.to_string()].into_iter().collect());
                }
                if let Some(canons) = self.eni_base_to_canons.get(s_eni) {
                    if canons.len() != 1 {
                        return Err(ConfigExtractError::new(format!(
                            "Terraform resource {} `{field_label}` references ambiguous ENI {} matching {} (fail-closed)",
                            py_repr(&res_label),
                            py_repr(s_eni),
                            py_repr_list(canons)
                        )));
                    }
                    return Ok([canons[0].clone()].into_iter().collect());
                }
                return Err(ConfigExtractError::new(format!(
                    "Terraform resource {} `{field_label}` references unresolved network interface {} not defined in plan (fail-closed)",
                    py_repr(&res_label),
                    py_repr(s_eni)
                )));
            }
        }
        if allow_cfg_fallback {
            let single = self.resolve_single_cfg_ref(
                &self.lookup_cfg_refs(res, "network_interface_id"),
                &self.eni_canon_set,
                &self.eni_base_to_canons,
                &res_label,
                field_label,
                "network interface",
            )?;
            return Ok([single].into_iter().collect());
        }
        Err(ConfigExtractError::new(format!(
            "Terraform resource {} is missing or has unresolved `{field_label}` (fail-closed)",
            py_repr(&res_label)
        )))
    }

    fn resolve_azure_rule_nsg_key(
        &self,
        res: &[(String, Val)],
        values: &[(String, Val)],
        rname: &str,
    ) -> Result<String, ConfigExtractError> {
        let rule_label = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_else(|| rname.to_string());
        let rg_norm = if !self.is_rc_unknown(res, "resource_group_name") {
            self.resolve_az_rg_norm(res, values, &rule_label)?
        } else {
            String::new()
        };
        let raw_nsg_name = if !self.is_rc_unknown(res, "network_security_group_name") {
            map_get(values, "network_security_group_name").filter(|v| !matches!(v, Val::Null))
        } else {
            None
        };
        let nsg_name_norm = if let Some(rn) = raw_nsg_name {
            let Some(s) = rn.as_str() else {
                return Err(ConfigExtractError::new(format!(
                    "Azure NSG rule {} `network_security_group_name` must be a string, got {}",
                    py_repr(&rule_label),
                    rn.py_type_name()
                )));
            };
            let t = s.trim();
            if t.is_empty() {
                String::new()
            } else {
                t.to_ascii_lowercase()
            }
        } else {
            String::new()
        };
        if !rg_norm.is_empty() && !nsg_name_norm.is_empty() {
            if let Some(matched_canon) = self
                .nsg_canonical_by_rg_name
                .get(&(rg_norm.clone(), nsg_name_norm.clone()))
            {
                return Ok(matched_canon.clone());
            }
            if !self.nsg_canon_set.is_empty() {
                return Err(ConfigExtractError::new(format!(
                    "Azure NSG rule {} references unresolved NSG (resource_group_name={}, network_security_group_name={}) not defined in plan (fail-closed)",
                    py_repr(&rule_label),
                    py_repr(&rg_norm),
                    py_repr(&nsg_name_norm)
                )));
            }
            return Ok(format!("az_nsg:{rg_norm}/{nsg_name_norm}"));
        }
        let cfg_nsg_refs = self.lookup_cfg_refs(res, "network_security_group_name");
        if cfg_nsg_refs.is_empty() {
            return Err(ConfigExtractError::new(format!(
                "Azure NSG rule {} is missing or has unresolved `resource_group_name` / `network_security_group_name` (fail-closed)",
                py_repr(&rule_label)
            )));
        }
        let cand = self.resolve_single_cfg_ref(
            &cfg_nsg_refs,
            &self.nsg_canon_set,
            &self.nsg_base_to_canons,
            &rule_label,
            "network_security_group_name",
            "Azure NSG",
        )?;
        let (cand_rg, cand_name) = self
            .nsg_rg_name_by_canon
            .get(&cand)
            .map(|(a, b)| (a.as_str(), b.as_str()))
            .unwrap_or(("", ""));
        if !rg_norm.is_empty() && !cand_rg.is_empty() && rg_norm != cand_rg {
            return Err(ConfigExtractError::new(format!(
                "Azure NSG rule {} `resource_group_name` {} conflicts with referenced NSG {} in resource group {} (fail-closed)",
                py_repr(&rule_label),
                py_repr(&rg_norm),
                py_repr(&cand),
                py_repr(cand_rg)
            )));
        }
        if !nsg_name_norm.is_empty() && !cand_name.is_empty() && nsg_name_norm != cand_name {
            return Err(ConfigExtractError::new(format!(
                "Azure NSG rule {} `network_security_group_name` {} conflicts with referenced NSG {} named {} (fail-closed)",
                py_repr(&rule_label),
                py_repr(&nsg_name_norm),
                py_repr(&cand),
                py_repr(cand_name)
            )));
        }
        Ok(cand)
    }

    fn resolve_azure_nsg_ref(
        &self,
        res: &[(String, Val)],
        values: &[(String, Val)],
        raw_nsg_ref: Option<&Val>,
        field_label: &str,
        allow_cfg_fallback: bool,
    ) -> Result<String, ConfigExtractError> {
        let res_label = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .or_else(|| map_get(res, "name").filter(|v| v.is_truthy()))
            .or_else(|| map_get(res, "type").filter(|v| v.is_truthy()))
            .map(Val::str_or_empty)
            .unwrap_or_else(|| "<resource>".to_string());
        let cfg_key = field_label.rsplit('.').next().unwrap_or(field_label);
        if let Some(raw_v) = raw_nsg_ref.filter(|v| !matches!(v, Val::Null)) {
            if !self.is_rc_unknown(res, cfg_key) {
                let sid = match raw_v.as_str() {
                    Some(s) if !s.trim().trim_end_matches('/').is_empty() => {
                        s.trim().trim_end_matches('/')
                    }
                    _ => {
                        return Err(ConfigExtractError::new(format!(
                            "Azure resource {} `{field_label}` must be a non-empty string, got {} (fail-closed)",
                            py_repr(&res_label),
                            raw_v.py_repr()
                        )));
                    }
                };
                if let Some(c) = self.nsg_canonical_by_id.get(sid) {
                    return Ok(c.clone());
                }
                let sid_low = sid.to_ascii_lowercase();
                if let Some(c) = self.nsg_canonical_by_id.get(&sid_low) {
                    return Ok(c.clone());
                }
                if self.nsg_canon_set.contains(sid) {
                    return Ok(sid.to_string());
                }
                if let Some(canons) = self.nsg_base_to_canons.get(sid) {
                    if canons.len() != 1 {
                        return Err(ConfigExtractError::new(format!(
                            "Azure resource {} `{field_label}` references ambiguous NSG {} matching {} (fail-closed)",
                            py_repr(&res_label),
                            py_repr(sid),
                            py_repr_list(canons)
                        )));
                    }
                    return Ok(canons[0].clone());
                }
                if let Some(parsed_arm) = parse_azure_arm_nsg_rg_name(sid) {
                    if let Some(c) = self.nsg_canonical_by_rg_name.get(&parsed_arm) {
                        return Ok(c.clone());
                    }
                    if !self.nsg_canon_set.is_empty() {
                        return Err(ConfigExtractError::new(format!(
                            "Azure resource {} `{field_label}` references unresolved NSG ARM ID {} not defined in plan (fail-closed)",
                            py_repr(&res_label),
                            py_repr(sid)
                        )));
                    }
                    return Ok(format!("az_nsg:{}/{}", parsed_arm.0, parsed_arm.1));
                }
                let rg_norm = self.resolve_az_rg_norm(res, values, &res_label)?;
                if let Some(c) = self
                    .nsg_canonical_by_rg_name
                    .get(&(rg_norm.clone(), sid_low.clone()))
                {
                    return Ok(c.clone());
                }
                if rg_norm.is_empty()
                    && self
                        .nsg_canons_by_name_lower
                        .get(&sid_low)
                        .is_some_and(|v| v.len() > 1)
                {
                    return Err(ConfigExtractError::new(format!(
                        "Azure resource {} `{field_label}` references ambiguous NSG name {} across multiple resource groups (fail-closed)",
                        py_repr(&res_label),
                        py_repr(sid)
                    )));
                }
                if !self.nsg_canonical_by_id.is_empty() {
                    return Err(ConfigExtractError::new(format!(
                        "Azure resource {} `{field_label}` references unresolved NSG {} not defined in plan (fail-closed)",
                        py_repr(&res_label),
                        py_repr(sid)
                    )));
                }
                return Ok(sid_low);
            }
        }
        if allow_cfg_fallback {
            return self.resolve_single_cfg_ref(
                &self.lookup_cfg_refs(res, cfg_key),
                &self.nsg_canon_set,
                &self.nsg_base_to_canons,
                &res_label,
                field_label,
                "Azure NSG",
            );
        }
        Err(ConfigExtractError::new(format!(
            "Azure resource {} is missing or has unresolved `{field_label}` (fail-closed)",
            py_repr(&res_label)
        )))
    }

    fn resolve_azure_single_target_key(
        &self,
        res: &[(String, Val)],
        raw_target_id: Option<&Val>,
        field_label: &str,
        canon_set: &HashSet<String>,
        base_to_canons: &HashMap<String, Vec<String>>,
        canonical_by_id: &HashMap<String, String>,
        tf_type_prefix: &str,
    ) -> Result<String, ConfigExtractError> {
        let res_label = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .or_else(|| map_get(res, "name").filter(|v| v.is_truthy()))
            .or_else(|| map_get(res, "type").filter(|v| v.is_truthy()))
            .map(Val::str_or_empty)
            .unwrap_or_else(|| "<resource>".to_string());
        let cfg_key = field_label.rsplit('.').next().unwrap_or(field_label);
        if let Some(raw_v) = raw_target_id.filter(|v| !matches!(v, Val::Null)) {
            if !self.is_rc_unknown(res, cfg_key) {
                let tid = match raw_v.as_str() {
                    Some(s) if !s.trim().trim_end_matches('/').is_empty() => {
                        s.trim().trim_end_matches('/')
                    }
                    _ => {
                        return Err(ConfigExtractError::new(format!(
                            "Azure resource {} `{field_label}` must be a non-empty string, got {} (fail-closed)",
                            py_repr(&res_label),
                            raw_v.py_repr()
                        )));
                    }
                };
                if let Some(c) = canonical_by_id.get(tid) {
                    return Ok(c.clone());
                }
                let tid_low = tid.to_ascii_lowercase();
                if let Some(c) = canonical_by_id.get(&tid_low) {
                    return Ok(c.clone());
                }
                if canon_set.contains(tid) {
                    return Ok(tid.to_string());
                }
                if let Some(canons) = base_to_canons.get(tid) {
                    if canons.len() != 1 {
                        return Err(ConfigExtractError::new(format!(
                            "Azure resource {} `{field_label}` references ambiguous target {} matching {} (fail-closed)",
                            py_repr(&res_label),
                            py_repr(tid),
                            py_repr_list(canons)
                        )));
                    }
                    return Ok(canons[0].clone());
                }
                if !canonical_by_id.is_empty() {
                    return Err(ConfigExtractError::new(format!(
                        "Azure resource {} `{field_label}` references unresolved target {} not defined in plan (fail-closed)",
                        py_repr(&res_label),
                        py_repr(tid)
                    )));
                }
                return Ok(tid_low);
            }
        }
        self.resolve_single_cfg_ref(
            &self.lookup_cfg_refs(res, cfg_key),
            canon_set,
            base_to_canons,
            &res_label,
            field_label,
            tf_type_prefix.trim_end_matches('.'),
        )
    }

    fn collect_attached_sgs(
        &self,
        res: &[(String, Val)],
        values: &[(String, Val)],
    ) -> Result<BTreeSet<String>, ConfigExtractError> {
        let res_label = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .or_else(|| map_get(res, "name").filter(|v| v.is_truthy()))
            .or_else(|| map_get(res, "type").filter(|v| v.is_truthy()))
            .map(Val::str_or_empty)
            .unwrap_or_else(|| "<resource>".to_string());
        let res_vpc = self.infer_aws_resource_vpc(res, values)?;
        let mut attached = BTreeSet::new();
        let mut field_entries: Vec<(String, String, Option<&Val>)> = vec![
            (
                "vpc_security_group_ids".to_string(),
                "vpc_security_group_ids".to_string(),
                map_get(values, "vpc_security_group_ids"),
            ),
            (
                "security_groups".to_string(),
                "security_groups".to_string(),
                map_get(values, "security_groups"),
            ),
            (
                "security_group_ids".to_string(),
                "security_group_ids".to_string(),
                map_get(values, "security_group_ids"),
            ),
        ];
        let mut present_nested_sg: HashSet<&str> = HashSet::new();
        let mut missing_nested_sg: HashSet<&str> = HashSet::new();
        for &(blk_key, sub_key) in &[
            ("network_configuration", "security_groups"),
            ("network_interfaces", "security_groups"),
            ("vpc_config", "security_group_ids"),
            ("vpc_options", "security_group_ids"),
            ("broker_node_group_info", "security_groups"),
        ] {
            let raw_blk = map_get(values, blk_key).filter(|v| !matches!(v, Val::Null));
            if let Some(rb) = raw_blk {
                if !matches!(rb, Val::Map(_) | Val::List(_)) {
                    return Err(ConfigExtractError::new(format!(
                        "Terraform resource {} `{blk_key}` must be a list or object, got {}",
                        py_repr(&res_label),
                        rb.py_type_name()
                    )));
                }
            }
            for blk in as_dict_list(raw_blk) {
                let sub_val = map_get(blk, sub_key).filter(|v| !matches!(v, Val::Null));
                if sub_val.is_none() {
                    missing_nested_sg.insert(sub_key);
                } else {
                    present_nested_sg.insert(sub_key);
                }
                field_entries.push((format!("{blk_key}.{sub_key}"), sub_key.to_string(), sub_val));
            }
        }

        for (field_label, base_field, ref_list_opt) in field_entries {
            let Some(ref_list_v) = ref_list_opt.filter(|v| !matches!(v, Val::Null)) else {
                continue;
            };
            let Some(ref_list) = ref_list_v.as_list() else {
                return Err(ConfigExtractError::new(format!(
                    "Terraform resource {} `{field_label}` must be a list, got {}",
                    py_repr(&res_label),
                    ref_list_v.py_type_name()
                )));
            };
            let field_is_unk = self.is_rc_unknown(res, &base_field);
            for r in ref_list {
                if matches!(r, Val::Null) && field_is_unk {
                    continue;
                }
                attached.extend(self.resolve_attached_sg_string(
                    r,
                    &res_label,
                    &field_label,
                    res_vpc.as_deref(),
                )?);
            }
        }

        for field in ["vpc_security_group_ids", "security_groups", "security_group_ids"] {
            let top_present = map_get(values, field).is_some_and(|v| !matches!(v, Val::Null));
            let has_concrete_val = (top_present || present_nested_sg.contains(field))
                && !missing_nested_sg.contains(field)
                && !self.is_rc_unknown(res, field);
            if has_concrete_val {
                continue;
            }
            let cfg_field_refs = self.lookup_cfg_refs(res, field);
            if cfg_field_refs.is_empty() {
                continue;
            }
            attached.extend(self.resolve_multi_cfg_refs(
                &cfg_field_refs,
                &self.sg_canon_set,
                &self.sg_base_to_canons,
                &res_label,
                field,
                "security group",
            )?);
        }
        Ok(attached)
    }

    fn collect_attached_enis(
        &self,
        res: &[(String, Val)],
        values: &[(String, Val)],
        rtype: &str,
    ) -> Result<BTreeSet<String>, ConfigExtractError> {
        let res_label = map_get(res, "address")
            .filter(|v| v.is_truthy())
            .or_else(|| map_get(res, "name").filter(|v| v.is_truthy()))
            .map(Val::str_or_empty)
            .unwrap_or_else(|| rtype.to_string());
        let mut attached_enis = BTreeSet::new();
        let raw_ni = map_get(values, "network_interface").filter(|v| !matches!(v, Val::Null));
        if let Some(rni) = raw_ni {
            if !matches!(rni, Val::Map(_) | Val::List(_)) {
                return Err(ConfigExtractError::new(format!(
                    "Terraform resource {} `network_interface` must be a list or object, got {}",
                    py_repr(&res_label),
                    rni.py_type_name()
                )));
            }
            for blk in as_dict_list(Some(rni)) {
                attached_enis.extend(self.resolve_eni_targets(
                    res,
                    map_get(blk, "network_interface_id"),
                    "network_interface.network_interface_id",
                    true,
                )?);
            }
        }
        let raw_nis = map_get(values, "network_interfaces").filter(|v| !matches!(v, Val::Null));
        let mut saw_missing_nis_eni = false;
        if let Some(rnis) = raw_nis {
            if !matches!(rnis, Val::Map(_) | Val::List(_)) {
                return Err(ConfigExtractError::new(format!(
                    "Terraform resource {} `network_interfaces` must be a list or object, got {}",
                    py_repr(&res_label),
                    rnis.py_type_name()
                )));
            }
            for blk in as_dict_list(Some(rnis)) {
                let raw_eid = map_get(blk, "network_interface_id").filter(|v| !matches!(v, Val::Null));
                if let Some(ev) = raw_eid {
                    if !matches!(ev, Val::Str(s) if s.is_empty()) {
                        attached_enis.extend(self.resolve_eni_targets(
                            res,
                            Some(ev),
                            "network_interfaces.network_interface_id",
                            false,
                        )?);
                        continue;
                    }
                }
                saw_missing_nis_eni = true;
            }
        }
        let cfg_ni_refs = self.lookup_cfg_refs(res, "network_interface_id");
        if (attached_enis.is_empty() || saw_missing_nis_eni) && !cfg_ni_refs.is_empty() && raw_ni.is_none()
        {
            attached_enis.extend(self.resolve_multi_cfg_refs(
                &cfg_ni_refs,
                &self.eni_canon_set,
                &self.eni_base_to_canons,
                &res_label,
                "network_interface_id",
                "network interface",
            )?);
        }
        Ok(attached_enis)
    }
}

fn index_base_addrs(addrs: &HashSet<String>) -> HashMap<String, HashSet<String>> {
    let mut by_base: HashMap<String, HashSet<String>> = HashMap::new();
    for a in addrs {
        by_base
            .entry(strip_tf_index_brackets(a))
            .or_default()
            .insert(a.clone());
    }
    by_base
}

pub fn extract_terraform(
    text: &str,
    max_replicas: i64,
    emit_pools: bool,
) -> Result<String, ConfigExtractError> {
    validate_max_replicas(max_replicas)?;
    let cleaned_text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let data = match parse_json_no_dups(cleaned_text) {
        Ok(v) => v,
        Err(JsonErr::DuplicateKey(k)) => {
            return Err(ConfigExtractError::new(format!(
                "JSON parse error: duplicate object key {}",
                py_repr(&k)
            )));
        }
        Err(JsonErr::Syntax { line, msg }) => {
            return Err(ConfigExtractError::new(format!(
                "Terraform plan JSON parse error at line {line}: {msg}"
            )));
        }
    };
    let Some(root_map) = data.as_map() else {
        return Err(ConfigExtractError::new("Terraform plan must be a JSON object"));
    };
    let Some(pv) = map_get(root_map, "planned_values").and_then(Val::as_map) else {
        return Err(ConfigExtractError::new(
            "Terraform plan JSON must contain `planned_values.root_module`",
        ));
    };
    let Some(pv_root) = map_get(pv, "root_module").and_then(Val::as_map) else {
        return Err(ConfigExtractError::new(
            "Terraform plan JSON must contain `planned_values.root_module`",
        ));
    };

    let mut collected = collect_tf_resources(pv_root, "")?;
    if collected.is_empty() {
        return Err(ConfigExtractError::new(
            "Terraform plan contains no managed resources in `planned_values.root_module`",
        ));
    }

    let mut config_refs: HashMap<(String, String), Vec<String>> = HashMap::new();
    if let Some(cfg_map) = map_get(root_map, "configuration").and_then(Val::as_map) {
        if let Some(cfg_root) = map_get(cfg_map, "root_module").and_then(Val::as_map) {
            let empty_bindings = HashMap::new();
            collect_tf_config_refs(cfg_root, "", &empty_bindings, &mut config_refs);
        }
    }

    let sg_rule_types: &[&str] = &[
        "aws_security_group",
        "aws_default_security_group",
        "aws_security_group_rule",
        "aws_vpc_security_group_ingress_rule",
        "aws_vpc_security_group_egress_rule",
    ];

    let mut collected_addrs: HashSet<String> = HashSet::new();
    let mut sg_addrs: HashSet<String> = HashSet::new();
    let mut eni_addrs: HashSet<String> = HashSet::new();
    let mut aws_vpc_addrs: HashSet<String> = HashSet::new();
    let mut aws_subnet_addrs: HashSet<String> = HashSet::new();
    let mut az_nsg_addrs: HashSet<String> = HashSet::new();
    let mut az_subnet_addrs: HashSet<String> = HashSet::new();
    let mut az_nic_addrs: HashSet<String> = HashSet::new();
    let mut gcp_net_addrs: HashSet<String> = HashSet::new();

    for (_, r) in &collected {
        if let Some(Val::Str(a)) = map_get(r, "address") {
            if !a.is_empty() {
                collected_addrs.insert(a.clone());
                let rt = map_get(r, "type").and_then(Val::as_str).unwrap_or("");
                if AWS_SG_TYPES.contains(&rt) {
                    sg_addrs.insert(a.clone());
                } else if rt == "aws_network_interface" {
                    eni_addrs.insert(a.clone());
                } else if matches!(rt, "aws_vpc" | "aws_default_vpc") {
                    aws_vpc_addrs.insert(a.clone());
                } else if matches!(rt, "aws_subnet" | "aws_default_subnet") {
                    aws_subnet_addrs.insert(a.clone());
                } else if rt == "azurerm_network_security_group" {
                    az_nsg_addrs.insert(a.clone());
                } else if rt == "azurerm_subnet" {
                    az_subnet_addrs.insert(a.clone());
                } else if rt == "azurerm_network_interface" {
                    az_nic_addrs.insert(a.clone());
                } else if rt == "google_compute_network" {
                    gcp_net_addrs.insert(a.clone());
                }
            }
        }
    }

    let mut rc_after_by_addr: HashMap<String, Vec<(String, Val)>> = HashMap::new();
    let mut rc_unknown_fields_by_addr: HashMap<String, HashSet<String>> = HashMap::new();

    if let Some(rc_val) = map_get(root_map, "resource_changes").filter(|v| !matches!(v, Val::Null)) {
        let Some(rc_list) = rc_val.as_list() else {
            return Err(ConfigExtractError::new(
                "Terraform plan `resource_changes` must be a JSON array",
            ));
        };
        let is_delete_only = |chg: &[(String, Val)]| -> bool {
            matches!(
                map_get(chg, "actions"),
                Some(Val::List(acts)) if acts.len() == 1 && matches!(acts[0], Val::Str(ref s) if s == "delete")
            )
        };
        for rc_v in rc_list {
            let Some(rc) = rc_v.as_map() else {
                return Err(ConfigExtractError::new(
                    "Terraform plan `resource_changes` entry must be a JSON object",
                ));
            };
            if matches!(map_get(rc, "mode"), Some(Val::Str(m)) if m == "data") {
                continue;
            }
            if let Some(chg) = map_get(rc, "change").and_then(Val::as_map) {
                if is_delete_only(chg) {
                    continue;
                }
            }
            if let Some(Val::Str(rc_a)) = map_get(rc, "address") {
                if !rc_a.is_empty() {
                    let rc_t = map_get(rc, "type").and_then(Val::as_str).unwrap_or("");
                    if AWS_SG_TYPES.contains(&rc_t) {
                        sg_addrs.insert(rc_a.clone());
                    } else if rc_t == "aws_network_interface" {
                        eni_addrs.insert(rc_a.clone());
                    } else if matches!(rc_t, "aws_vpc" | "aws_default_vpc") {
                        aws_vpc_addrs.insert(rc_a.clone());
                    } else if matches!(rc_t, "aws_subnet" | "aws_default_subnet") {
                        aws_subnet_addrs.insert(rc_a.clone());
                    } else if rc_t == "azurerm_network_security_group" {
                        az_nsg_addrs.insert(rc_a.clone());
                    } else if rc_t == "azurerm_subnet" {
                        az_subnet_addrs.insert(rc_a.clone());
                    } else if rc_t == "azurerm_network_interface" {
                        az_nic_addrs.insert(rc_a.clone());
                    } else if rc_t == "google_compute_network" {
                        gcp_net_addrs.insert(rc_a.clone());
                    }
                }
            }
        }

        let sg_base_to_addrs = index_base_addrs(&sg_addrs);
        let eni_base_to_addrs = index_base_addrs(&eni_addrs);
        let aws_vpc_base_to_addrs = index_base_addrs(&aws_vpc_addrs);
        let aws_subnet_base_to_addrs = index_base_addrs(&aws_subnet_addrs);
        let az_nsg_base_to_addrs = index_base_addrs(&az_nsg_addrs);
        let az_subnet_base_to_addrs = index_base_addrs(&az_subnet_addrs);
        let az_nic_base_to_addrs = index_base_addrs(&az_nic_addrs);
        let gcp_net_base_to_addrs = index_base_addrs(&gcp_net_addrs);

        let collect_cfg_targets = |rc_keys: &[String],
                                   field: &str,
                                   target_addrs: &HashSet<String>,
                                   target_base_to_addrs: &HashMap<String, HashSet<String>>|
         -> (BTreeSet<String>, bool) {
            let mut cands = BTreeSet::new();
            let mut has_non_target = false;
            for a_key in rc_keys {
                if let Some(refs) = config_refs.get(&(a_key.clone(), field.to_string())) {
                    for r in refs {
                        if target_addrs.contains(r.as_str()) {
                            cands.insert(r.clone());
                        } else if let Some(b_set) = target_base_to_addrs.get(r.as_str()) {
                            cands.extend(b_set.iter().cloned());
                        } else {
                            has_non_target = true;
                        }
                    }
                }
            }
            (cands, has_non_target)
        };

        for rc_v in rc_list {
            let Some(rc) = rc_v.as_map() else {
                continue;
            };
            if matches!(map_get(rc, "mode"), Some(Val::Str(m)) if m == "data") {
                continue;
            }
            let Some(change) = map_get(rc, "change").and_then(Val::as_map) else {
                continue;
            };
            if is_delete_only(change) {
                continue;
            }
            let rc_addr = map_get(rc, "address")
                .filter(|v| v.is_truthy())
                .map(Val::str_or_empty)
                .unwrap_or_default();
            let rc_base_addr = strip_tf_index_brackets(&rc_addr);
            let rc_keys: Vec<String> = if rc_base_addr != rc_addr {
                vec![rc_addr.clone(), rc_base_addr]
            } else {
                vec![rc_addr.clone()]
            };
            let rc_type = map_get(rc, "type")
                .filter(|v| v.is_truthy())
                .map(Val::str_or_empty)
                .unwrap_or_default();

            let mut resolvable_specs: Vec<(&str, &HashSet<String>, &HashMap<String, HashSet<String>>, &str)> =
                Vec::new();
            let mut multi_resolvable_specs: Vec<(&str, &HashSet<String>, &HashMap<String, HashSet<String>>)> =
                Vec::new();

            if matches!(
                rc_type.as_str(),
                "aws_security_group_rule"
                    | "aws_vpc_security_group_ingress_rule"
                    | "aws_vpc_security_group_egress_rule"
            ) {
                resolvable_specs.push(("security_group_id", &sg_addrs, &sg_base_to_addrs, "security groups"));
            } else if rc_type == "aws_network_interface_sg_attachment" {
                resolvable_specs.push(("security_group_id", &sg_addrs, &sg_base_to_addrs, "security groups"));
                resolvable_specs.push(("network_interface_id", &eni_addrs, &eni_base_to_addrs, "network interfaces"));
            } else if AWS_SG_TYPES.contains(&rc_type.as_str()) {
                resolvable_specs.push(("vpc_id", &aws_vpc_addrs, &aws_vpc_base_to_addrs, "AWS VPCs"));
            } else if matches!(rc_type.as_str(), "aws_subnet" | "aws_default_subnet") {
                resolvable_specs.push(("vpc_id", &aws_vpc_addrs, &aws_vpc_base_to_addrs, "AWS VPCs"));
            } else if rc_type.starts_with("aws_") && !sg_rule_types.contains(&rc_type.as_str()) {
                resolvable_specs.push(("vpc_id", &aws_vpc_addrs, &aws_vpc_base_to_addrs, "AWS VPCs"));
                resolvable_specs.push(("subnet_id", &aws_subnet_addrs, &aws_subnet_base_to_addrs, "AWS subnets"));
                for mf in ["vpc_security_group_ids", "security_groups", "security_group_ids"] {
                    multi_resolvable_specs.push((mf, &sg_addrs, &sg_base_to_addrs));
                }
            } else if rc_type == "azurerm_subnet_network_security_group_association" {
                resolvable_specs.push(("network_security_group_id", &az_nsg_addrs, &az_nsg_base_to_addrs, "Azure NSGs"));
                resolvable_specs.push(("subnet_id", &az_subnet_addrs, &az_subnet_base_to_addrs, "Azure subnets"));
            } else if rc_type == "azurerm_network_interface_security_group_association" {
                resolvable_specs.push(("network_security_group_id", &az_nsg_addrs, &az_nsg_base_to_addrs, "Azure NSGs"));
                resolvable_specs.push(("network_interface_id", &az_nic_addrs, &az_nic_base_to_addrs, "Azure NICs"));
            } else if matches!(rc_type.as_str(), "azurerm_subnet" | "azurerm_network_interface") {
                resolvable_specs.push(("network_security_group_id", &az_nsg_addrs, &az_nsg_base_to_addrs, "Azure NSGs"));
            } else if rc_type.starts_with("azurerm_") && TF_DB_TYPES.contains(&rc_type.as_str()) {
                resolvable_specs.push(("network_security_group_id", &az_nsg_addrs, &az_nsg_base_to_addrs, "Azure NSGs"));
                for db_sub_f in ["delegated_subnet_id", "subnet_id"] {
                    resolvable_specs.push((db_sub_f, &az_subnet_addrs, &az_subnet_base_to_addrs, "Azure subnets"));
                }
            } else if matches!(rc_type.as_str(), "google_compute_firewall" | "google_compute_subnetwork") {
                resolvable_specs.push(("network", &gcp_net_addrs, &gcp_net_base_to_addrs, "GCP networks"));
            }

            let err_addr = || -> String {
                map_get(rc, "address")
                    .filter(|v| v.is_truthy())
                    .or_else(|| map_get(rc, "name").filter(|v| v.is_truthy()))
                    .map_or_else(|| "'<unknown>'".to_string(), Val::py_repr)
            };

            let after_unknown = map_get(change, "after_unknown");
            let mut allowed_top_fields: HashSet<String> = HashSet::new();
            if let Some(au_map) = after_unknown.and_then(Val::as_map) {
                if !rc_addr.is_empty() {
                    let entry = rc_unknown_fields_by_addr.entry(rc_addr.clone()).or_default();
                    for (uk, uv) in au_map {
                        if has_unknown_true(uv) {
                            entry.insert(uk.clone());
                        }
                    }
                }
                for (f_name, t_addrs, t_base, t_label) in resolvable_specs {
                    if matches!(map_get(au_map, f_name), Some(Val::Bool(true))) {
                        let (cands, has_non_target) =
                            collect_cfg_targets(&rc_keys, f_name, t_addrs, t_base);
                        if cands.len() > 1 {
                            let c_vec: Vec<String> = cands.into_iter().collect();
                            return Err(ConfigExtractError::new(format!(
                                "Terraform resource {} has unknown `{f_name}` with ambiguous references matching multiple {t_label} {} (fail-closed)",
                                err_addr(),
                                py_repr_list(&c_vec)
                            )));
                        }
                        if has_non_target {
                            return Err(ConfigExtractError::new(format!(
                                "Terraform resource {} has unknown `{f_name}` with unresolved or non-target references in `configuration` (fail-closed)",
                                err_addr()
                            )));
                        }
                        if cands.len() == 1 {
                            allowed_top_fields.insert(f_name.to_string());
                        }
                    }
                }
                for (f_name, t_addrs, t_base) in multi_resolvable_specs {
                    let is_unk = match map_get(au_map, f_name) {
                        Some(Val::Bool(true)) => true,
                        Some(Val::List(l)) => {
                            l.iter().any(|x| matches!(x, Val::Bool(true)))
                                && l.iter().all(|x| matches!(x, Val::Bool(_)))
                        }
                        _ => false,
                    };
                    if is_unk {
                        let (cands, has_non_target) =
                            collect_cfg_targets(&rc_keys, f_name, t_addrs, t_base);
                        if has_non_target {
                            return Err(ConfigExtractError::new(format!(
                                "Terraform resource {} has unknown `{f_name}` with unresolved or non-target references in `configuration` (fail-closed)",
                                err_addr()
                            )));
                        }
                        if !cands.is_empty() {
                            allowed_top_fields.insert(f_name.to_string());
                        }
                    }
                }
            }
            if let Some(au_val) = after_unknown {
                if matches!(au_val, Val::Bool(true) | Val::Map(_)) {
                    if let Some(bad_field) =
                        find_unknown_non_benign_field(au_val, "", false, &allowed_top_fields)
                    {
                        if bad_field.contains("prefix_list_id") {
                            return Err(ConfigExtractError::new(format!(
                                "Terraform resource {} has unknown AWS prefix list attribute {} in `change.after_unknown`: AWS prefix lists are opaque in static plan extraction (fail-closed)",
                                err_addr(),
                                py_repr(&bad_field)
                            )));
                        }
                        return Err(ConfigExtractError::new(format!(
                            "Terraform resource {} has unknown non-benign attribute {} in `change.after_unknown`",
                            err_addr(),
                            py_repr(&bad_field)
                        )));
                    }
                }
            }

            if let Some(Val::Map(after_obj)) = map_get(change, "after") {
                if !rc_addr.is_empty() {
                    rc_after_by_addr.insert(rc_addr.clone(), after_obj.clone());
                    if collected_addrs.insert(rc_addr.clone()) {
                        let parts = split_tf_addr_segments(&rc_addr)
                            .unwrap_or_else(|| rc_addr.split('.').map(str::to_string).collect());
                        let mut mod_parts = Vec::new();
                        let mut p_idx = 0usize;
                        while p_idx + 1 < parts.len() && parts[p_idx] == "module" {
                            mod_parts.push(parts[p_idx + 1].clone());
                            p_idx += 2;
                        }
                        let rc_prefix = mod_parts.join("_");
                        let mode_v = map_get(rc, "mode")
                            .filter(|v| v.is_truthy())
                            .cloned()
                            .unwrap_or_else(|| Val::Str("managed".to_string()));
                        let name_v = map_get(rc, "name")
                            .filter(|v| v.is_truthy())
                            .cloned()
                            .unwrap_or_else(|| Val::Str(String::new()));
                        let idx_v = map_get(rc, "index").cloned().unwrap_or(Val::Null);
                        collected.push((
                            rc_prefix,
                            vec![
                                ("address".to_string(), Val::Str(rc_addr)),
                                ("mode".to_string(), mode_v),
                                ("type".to_string(), Val::Str(rc_type)),
                                ("name".to_string(), name_v),
                                ("index".to_string(), idx_v),
                                ("values".to_string(), Val::Map(after_obj.clone())),
                            ],
                        ));
                    }
                }
            }
        }
    }

    for (_, res) in &collected {
        for key in ["type", "name", "address"] {
            if let Some(val) = map_get(res, key).filter(|v| !matches!(v, Val::Null)) {
                validate_raw_name(&val.str_or_empty(), &format!("Terraform resource {key}"))?;
            }
        }
    }

    collected.sort_by(|a, b| {
        let key_of = |(pfx, res): &(String, Vec<(String, Val)>)| {
            let t = map_get(res, "type")
                .filter(|v| v.is_truthy())
                .map(Val::str_or_empty)
                .unwrap_or_default();
            let n = map_get(res, "name")
                .filter(|v| v.is_truthy())
                .map(Val::str_or_empty)
                .unwrap_or_default();
            let idx = match map_get(res, "index") {
                None | Some(Val::Null) => String::new(),
                Some(v) => v.str_or_empty(),
            };
            let ad = map_get(res, "address")
                .filter(|v| v.is_truthy())
                .map(Val::str_or_empty)
                .unwrap_or_default();
            (pfx.clone(), t, n, idx, ad)
        };
        key_of(a).cmp(&key_of(b))
    });

    let mut ctx = TfContext {
        config_refs,
        rc_after_by_addr,
        rc_unknown_fields_by_addr,
        vpc_canon_set: HashSet::new(),
        vpc_base_to_canons: HashMap::new(),
        vpc_canonical_by_id: HashMap::new(),
        gcp_net_canon_set: HashSet::new(),
        gcp_net_base_to_canons: HashMap::new(),
        gcp_net_by_canon: HashMap::new(),
        az_rg_canon_set: HashSet::new(),
        az_rg_base_to_canons: HashMap::new(),
        az_rg_name_by_canon: HashMap::new(),
        aws_subnet_canon_set: HashSet::new(),
        aws_subnet_base_to_canons: HashMap::new(),
        subnet_vpc_by_key: HashMap::new(),
        gcp_subnet_canon_set: HashSet::new(),
        gcp_subnet_base_to_canons: HashMap::new(),
        gcp_subnet_to_net: HashMap::new(),
        subnet_group_vpc: HashMap::new(),
        sg_canon_set: HashSet::new(),
        sg_base_to_canons: HashMap::new(),
        sg_canonical_by_id: HashMap::new(),
        sg_canonical_by_id_lower: HashMap::new(),
        sg_by_name: HashMap::new(),
        eni_canon_set: HashSet::new(),
        eni_base_to_canons: HashMap::new(),
        eni_canonical_by_id: HashMap::new(),
        eni_canonical_by_id_lower: HashMap::new(),
        eni_vpc_by_canon: HashMap::new(),
        eni_sgs: HashMap::new(),
        nsg_canon_set: HashSet::new(),
        nsg_base_to_canons: HashMap::new(),
        nsg_canonical_by_id: HashMap::new(),
        nsg_rg_name_by_canon: HashMap::new(),
        nsg_canonical_by_rg_name: HashMap::new(),
        nsg_canons_by_name_lower: HashMap::new(),
        az_subnet_canon_set: HashSet::new(),
        az_subnet_base_to_canons: HashMap::new(),
        az_subnet_canonical_by_id: HashMap::new(),
        az_nic_canon_set: HashSet::new(),
        az_nic_base_to_canons: HashMap::new(),
        az_nic_canonical_by_id: HashMap::new(),
    };

    // Pass 5a: VPCs, GCP networks, Azure RGs
    for (pfx, res) in &collected {
        let rt = map_get(res, "type")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        if matches!(rt.as_str(), "aws_vpc" | "aws_default_vpc") {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.vpc_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.vpc_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            if let Some(Val::Str(vpc_id)) = map_get(&eff, "id") {
                let vid = vpc_id.trim();
                if !vid.is_empty() {
                    ctx.vpc_canonical_by_id.insert(vid.to_string(), canon.clone());
                    ctx.vpc_canonical_by_id
                        .entry(vid.to_ascii_lowercase())
                        .or_insert(canon);
                }
            }
        } else if rt == "google_compute_network" {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.gcp_net_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.gcp_net_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            let src_val = map_get(&eff, "name")
                .filter(|v| v.is_truthy())
                .or_else(|| map_get(&eff, "self_link").filter(|v| v.is_truthy()))
                .or_else(|| map_get(&eff, "id").filter(|v| v.is_truthy()))
                .or_else(|| map_get(res, "name").filter(|v| v.is_truthy()));
            let net_name = canonical_gcp_network(src_val)?;
            ctx.gcp_net_by_canon.insert(canon, net_name);
        } else if rt == "azurerm_resource_group" {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.az_rg_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.az_rg_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            if let Some(rg_val) = map_get(&eff, "name").filter(|v| !matches!(v, Val::Null)) {
                let Some(rs) = rg_val.as_str() else {
                    return Err(ConfigExtractError::new(format!(
                        "Azure resource group {} `name` must be a string, got {}",
                        py_repr(&canon),
                        rg_val.py_type_name()
                    )));
                };
                if !rs.trim().is_empty() {
                    ctx.az_rg_name_by_canon
                        .insert(canon, rs.trim().to_ascii_lowercase());
                }
            }
        }
    }

    // Pass 5b: AWS & GCP subnets
    for (pfx, res) in &collected {
        let rt = map_get(res, "type")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        if matches!(rt.as_str(), "aws_subnet" | "aws_default_subnet") {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.aws_subnet_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.aws_subnet_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            let sub_vpc: Option<String> = match map_get(&eff, "vpc_id") {
                Some(Val::Str(raw_v)) if !raw_v.trim().is_empty() && !ctx.is_rc_unknown(res, "vpc_id") => {
                    Some(ctx.lookup_vpc_literal(raw_v))
                }
                _ => {
                    let cfg_vpc_refs = ctx.lookup_cfg_refs(res, "vpc_id");
                    if !cfg_vpc_refs.is_empty() {
                        Some(ctx.resolve_single_cfg_ref(
                            &cfg_vpc_refs,
                            &ctx.vpc_canon_set,
                            &ctx.vpc_base_to_canons,
                            &canon,
                            "vpc_id",
                            "AWS VPC",
                        )?)
                    } else {
                        None
                    }
                }
            };
            if let Some(sv) = sub_vpc {
                ctx.subnet_vpc_by_key.insert(canon.clone(), sv.clone());
                if let Some(Val::Str(sub_id)) = map_get(&eff, "id") {
                    let sid = sub_id.trim().trim_end_matches('/');
                    if !sid.is_empty() {
                        ctx.subnet_vpc_by_key.insert(sid.to_string(), sv.clone());
                        ctx.subnet_vpc_by_key
                            .entry(sid.to_ascii_lowercase())
                            .or_insert(sv);
                    }
                }
            }
        } else if rt == "google_compute_subnetwork" {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.gcp_subnet_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.gcp_subnet_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            let gnet = match map_get(&eff, "network") {
                Some(Val::Str(raw_gnet))
                    if !raw_gnet.trim().is_empty() && !ctx.is_rc_unknown(res, "network") =>
                {
                    canonical_gcp_network(Some(&Val::Str(raw_gnet.clone())))?
                }
                _ => ctx.resolve_gcp_cfg_network(res, &canon)?,
            };
            ctx.gcp_subnet_to_net.insert(canon.clone(), gnet.clone());
            for s_attr in ["name", "id", "self_link"] {
                if let Some(Val::Str(s_val)) = map_get(&eff, s_attr) {
                    if !s_val.trim().is_empty() {
                        let s_norm = s_val.trim().trim_end_matches('/');
                        if !s_norm.is_empty() {
                            ctx.gcp_subnet_to_net.insert(s_norm.to_string(), gnet.clone());
                        }
                        let canon_sub =
                            canonical_gcp_segment(Some(&Val::Str(s_val.clone())), "subnetworks", "")?;
                        if !canon_sub.is_empty() {
                            ctx.gcp_subnet_to_net.insert(canon_sub, gnet.clone());
                        }
                    }
                }
            }
        }
    }

    for (base_c, canons) in &ctx.aws_subnet_base_to_canons {
        if canons.len() == 1 {
            if let Some(v) = ctx.subnet_vpc_by_key.get(&canons[0]).cloned() {
                ctx.subnet_vpc_by_key.entry(base_c.clone()).or_insert(v);
            }
        }
    }

    // Pass 5c: AWS subnet groups
    for (pfx, res) in &collected {
        let rt = map_get(res, "type")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        if matches!(
            rt.as_str(),
            "aws_db_subnet_group"
                | "aws_elasticache_subnet_group"
                | "aws_redshift_subnet_group"
                | "aws_docdb_subnet_group"
                | "aws_neptune_subnet_group"
                | "aws_memorydb_subnet_group"
        ) {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            let mut s_vpcs: BTreeSet<String> = BTreeSet::new();
            let mut all_known_vpcs = true;
            if let Some(Val::List(raw_sids)) = map_get(&eff, "subnet_ids") {
                if !ctx.is_rc_unknown(res, "subnet_ids") {
                    for sid in raw_sids {
                        if let Some(s) = sid.as_str() {
                            let s_key = s.trim().trim_end_matches('/');
                            if let Some(mv) = ctx
                                .subnet_vpc_by_key
                                .get(s_key)
                                .or_else(|| ctx.subnet_vpc_by_key.get(&s_key.to_ascii_lowercase()))
                            {
                                s_vpcs.insert(mv.clone());
                            } else {
                                all_known_vpcs = false;
                            }
                        } else {
                            all_known_vpcs = false;
                        }
                    }
                } else {
                    let cfg_sids = ctx.lookup_cfg_refs(res, "subnet_ids");
                    if !cfg_sids.is_empty() {
                        for sc in ctx.resolve_multi_cfg_refs(
                            &cfg_sids,
                            &ctx.aws_subnet_canon_set,
                            &ctx.aws_subnet_base_to_canons,
                            &canon,
                            "subnet_ids",
                            "AWS subnet",
                        )? {
                            if let Some(v) = ctx.subnet_vpc_by_key.get(&sc) {
                                s_vpcs.insert(v.clone());
                            } else {
                                all_known_vpcs = false;
                            }
                        }
                    }
                }
            } else {
                let cfg_sids = ctx.lookup_cfg_refs(res, "subnet_ids");
                if !cfg_sids.is_empty() {
                    for sc in ctx.resolve_multi_cfg_refs(
                        &cfg_sids,
                        &ctx.aws_subnet_canon_set,
                        &ctx.aws_subnet_base_to_canons,
                        &canon,
                        "subnet_ids",
                        "AWS subnet",
                    )? {
                        if let Some(v) = ctx.subnet_vpc_by_key.get(&sc) {
                            s_vpcs.insert(v.clone());
                        } else {
                            all_known_vpcs = false;
                        }
                    }
                }
            }
            if all_known_vpcs && s_vpcs.len() == 1 {
                let g_vpc = s_vpcs.into_iter().next().unwrap();
                ctx.subnet_group_vpc.insert(canon.clone(), g_vpc.clone());
                for g_attr in ["name", "id"] {
                    if let Some(Val::Str(gv)) = map_get(&eff, g_attr) {
                        if !gv.trim().is_empty() {
                            ctx.subnet_group_vpc
                                .insert(gv.trim().to_string(), g_vpc.clone());
                        }
                    }
                }
            }
        }
    }

    // Pass 5d: AWS SGs/ENIs and Azure NSGs/Subnets/NICs
    for (pfx, res) in &collected {
        let rt = map_get(res, "type")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        if AWS_SG_TYPES.contains(&rt.as_str()) {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.sg_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.sg_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            if let Some(Val::Str(sg_id)) = map_get(&eff, "id") {
                let sid = sg_id.trim();
                if !sid.is_empty() {
                    ctx.sg_canonical_by_id.insert(sid.to_string(), canon.clone());
                    ctx.sg_canonical_by_id_lower
                        .entry(sid.to_ascii_lowercase())
                        .or_insert(canon.clone());
                }
            }
            let sg_vpc = ctx.infer_aws_resource_vpc(res, &eff)?;
            let raw_sg_name = map_get(&eff, "name");
            let sg_name: Option<String> = match raw_sg_name {
                Some(Val::Str(s)) if !s.trim().is_empty() => Some(s.trim().to_string()),
                None | Some(Val::Null) if rt == "aws_default_security_group" => Some("default".to_string()),
                _ => None,
            };
            if let Some(sn) = sg_name {
                let entries = ctx.sg_by_name.entry(sn).or_default();
                if !entries.iter().any(|(c, _)| c == &canon) {
                    entries.push((canon, sg_vpc));
                }
            }
        } else if rt == "aws_network_interface" {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.eni_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.eni_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            if let Some(Val::Str(eni_id)) = map_get(&eff, "id") {
                let eid = eni_id.trim();
                if !eid.is_empty() {
                    ctx.eni_canonical_by_id.insert(eid.to_string(), canon.clone());
                    ctx.eni_canonical_by_id_lower
                        .entry(eid.to_ascii_lowercase())
                        .or_insert(canon.clone());
                }
            }
            let evpc = ctx.infer_aws_resource_vpc(res, &eff)?;
            ctx.eni_vpc_by_canon.insert(canon.clone(), evpc);
            ctx.eni_sgs.entry(canon).or_default();
        } else if rt == "azurerm_network_security_group" {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.nsg_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.nsg_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            let mut rg_norm = ctx.resolve_az_rg_norm(res, &eff, &canon)?;
            let raw_nsg_name = map_get(&eff, "name").filter(|v| !matches!(v, Val::Null));
            let mut name_norm = if let Some(rn) = raw_nsg_name {
                let Some(s) = rn.as_str() else {
                    return Err(ConfigExtractError::new(format!(
                        "Azure NSG {} `name` must be a string, got {}",
                        py_repr(&canon),
                        rn.py_type_name()
                    )));
                };
                s.trim().to_ascii_lowercase()
            } else {
                String::new()
            };
            if let Some(raw_nsg_id) = map_get(&eff, "id").filter(|v| !matches!(v, Val::Null)) {
                let Some(rs) = raw_nsg_id.as_str() else {
                    return Err(ConfigExtractError::new(format!(
                        "Azure NSG {} `id` must be a string, got {}",
                        py_repr(&canon),
                        raw_nsg_id.py_type_name()
                    )));
                };
                let sid = rs.trim().trim_end_matches('/');
                if !sid.is_empty() {
                    ctx.nsg_canonical_by_id.insert(sid.to_string(), canon.clone());
                    ctx.nsg_canonical_by_id
                        .insert(sid.to_ascii_lowercase(), canon.clone());
                    if let Some((arm_rg, arm_name)) = parse_azure_arm_nsg_rg_name(sid) {
                        if rg_norm.is_empty() {
                            rg_norm = arm_rg;
                        }
                        if name_norm.is_empty() {
                            name_norm = arm_name;
                        }
                    }
                }
            }
            ctx.nsg_rg_name_by_canon
                .insert(canon.clone(), (rg_norm.clone(), name_norm.clone()));
            if !name_norm.is_empty() {
                if let Some(prev_nsg) = ctx
                    .nsg_canonical_by_rg_name
                    .get(&(rg_norm.clone(), name_norm.clone()))
                {
                    if prev_nsg != &canon {
                        return Err(ConfigExtractError::new(format!(
                            "duplicate Azure NSG (resource_group_name={}, name={}) across {} and {} (fail-closed)",
                            py_repr(&rg_norm),
                            py_repr(&name_norm),
                            py_repr(prev_nsg),
                            py_repr(&canon)
                        )));
                    }
                }
                ctx.nsg_canonical_by_rg_name
                    .insert((rg_norm.clone(), name_norm.clone()), canon.clone());
                let by_name_entries = ctx
                    .nsg_canons_by_name_lower
                    .entry(name_norm.clone())
                    .or_default();
                if !by_name_entries.iter().any(|(_, c)| c == &canon) {
                    by_name_entries.push((rg_norm, canon));
                }
                if by_name_entries.len() > 1 && by_name_entries.iter().any(|(r, _)| r.is_empty()) {
                    return Err(ConfigExtractError::new(format!(
                        "ambiguous Azure NSG name {} across multiple NSGs without `resource_group_name` (fail-closed)",
                        py_repr(&name_norm)
                    )));
                }
            }
        } else if rt == "azurerm_subnet" {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.az_subnet_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.az_subnet_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            if let Some(Val::Str(raw_sub_id)) = map_get(&eff, "id") {
                let sid = raw_sub_id.trim().trim_end_matches('/');
                if !sid.is_empty() {
                    ctx.az_subnet_canonical_by_id
                        .insert(sid.to_string(), canon.clone());
                    ctx.az_subnet_canonical_by_id
                        .insert(sid.to_ascii_lowercase(), canon);
                }
            }
        } else if rt == "azurerm_network_interface" {
            let eff = ctx.effective_values(res)?;
            let canon = TfContext::res_canon_addr(pfx, res);
            ctx.az_nic_canon_set.insert(canon.clone());
            let base_c = strip_tf_index_brackets(&canon);
            let list = ctx.az_nic_base_to_canons.entry(base_c).or_default();
            if !list.contains(&canon) {
                list.push(canon.clone());
            }
            if let Some(Val::Str(raw_nic_id)) = map_get(&eff, "id") {
                let nid = raw_nic_id.trim().trim_end_matches('/');
                if !nid.is_empty() {
                    ctx.az_nic_canonical_by_id
                        .insert(nid.to_string(), canon.clone());
                    ctx.az_nic_canonical_by_id
                        .insert(nid.to_ascii_lowercase(), canon);
                }
            }
        }
    }

    // Stage 7: Main resource loop
    let mut has_public_ingress = false;
    let mut has_broad_public_ingress = false;
    let mut public_db_exposed = false;
    let mut broad_public_db_exposed = false;
    let mut external_db_exposed = false;
    let mut has_unencrypted_storage = false;
    let mut publicly_accessible = false;

    let mut public_sg_ids: HashSet<String> = HashSet::new();
    let mut broad_public_sg_ids: HashSet<String> = HashSet::new();
    let mut external_sg_ids: HashSet<String> = HashSet::new();
    let mut db_sg_refs: HashSet<String> = HashSet::new();
    let mut per_db_sg_refs: Vec<BTreeSet<String>> = Vec::new();
    let mut per_non_db_sg_refs: Vec<BTreeSet<String>> = Vec::new();
    let mut pending_non_db_with_enis: Vec<(BTreeSet<String>, BTreeSet<String>)> = Vec::new();
    let mut pending_az_db_subnets: Vec<(BTreeSet<String>, BTreeSet<String>)> = Vec::new();
    let mut az_subnet_nsgs: HashMap<String, BTreeSet<String>> = HashMap::new();
    let mut az_nic_nsgs: HashMap<String, BTreeSet<String>> = HashMap::new();
    let mut per_gcp_sql_nets: Vec<(Vec<String>, BTreeSet<String>)> = Vec::new();
    let mut sg_all_cidrs: HashMap<String, Vec<String>> = HashMap::new();
    let mut sg_db_cidrs: HashMap<String, Vec<String>> = HashMap::new();

    let mut record_sg_cidrs =
        |sg_key: &str, cidrs: &[String], touches_db: bool| -> Result<(), ConfigExtractError> {
            parse_cidr_str_entries(cidrs, false)?;
            sg_all_cidrs
                .entry(sg_key.to_string())
                .or_default()
                .extend(cidrs.iter().cloned());
            if touches_db {
                sg_db_cidrs
                    .entry(sg_key.to_string())
                    .or_default()
                    .extend(cidrs.iter().cloned());
            }
            Ok(())
        };

    type GroupKey = (String, String, String);
    let mut grouped: HashMap<GroupKey, Vec<Vec<(String, Val)>>> = HashMap::new();
    let mut pool_rows: Vec<(bool, bool)> = Vec::new();

    for (prefix, res) in &collected {
        let rtype = map_get(res, "type")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        let rname = map_get(res, "name")
            .filter(|v| v.is_truthy())
            .map(Val::str_or_empty)
            .unwrap_or_default();
        let values = ctx.effective_values(res)?;
        grouped
            .entry((prefix.clone(), rtype.clone(), rname.clone()))
            .or_default()
            .push(res.clone());

        let mut res_public = false;
        let mut res_encrypted = true;
        let is_db = TF_DB_TYPES.contains(&rtype.as_str());

        if matches!(map_get(&values, "publicly_accessible"), Some(Val::Bool(true)))
            || matches!(
                map_get(&values, "associate_public_ip_address"),
                Some(Val::Bool(true))
            )
        {
            publicly_accessible = true;
            res_public = true;
            if is_db {
                public_db_exposed = true;
            }
        }

        let mut ip_cfgs: Vec<&[(String, Val)]> = as_dict_list(map_get(&values, "ip_configuration"));
        for setting in as_dict_list(map_get(&values, "settings")) {
            ip_cfgs.extend(as_dict_list(map_get(setting, "ip_configuration")));
        }
        let mut auth_net_cidrs: Vec<String> = Vec::new();
        let mut sql_gcp_nets: BTreeSet<String> = BTreeSet::new();
        for ip_cfg in ip_cfgs {
            if matches!(map_get(ip_cfg, "ipv4_enabled"), Some(Val::Bool(true))) {
                publicly_accessible = true;
                res_public = true;
                has_public_ingress = true;
                if is_db {
                    public_db_exposed = true;
                }
            }
            if let Some(raw_priv_net) = map_get(ip_cfg, "private_network").filter(|v| !matches!(v, Val::Null)) {
                let keep = match raw_priv_net.as_str() {
                    Some(s) => !s.trim().is_empty(),
                    None => true,
                };
                if keep {
                    sql_gcp_nets.insert(canonical_gcp_network(Some(raw_priv_net))?);
                }
            }
            if let Some(raw_auth) = map_get(ip_cfg, "authorized_networks").filter(|v| !matches!(v, Val::Null)) {
                if !matches!(raw_auth, Val::Map(_) | Val::List(_)) {
                    return Err(ConfigExtractError::new(
                        "GCP Cloud SQL `authorized_networks` must be a list or object",
                    ));
                }
                for an in as_dict_list(Some(raw_auth)) {
                    match map_get(an, "value").and_then(Val::as_str) {
                        Some(vs) if !vs.trim().is_empty() => auth_net_cidrs.push(vs.trim().to_string()),
                        _ => {
                            return Err(ConfigExtractError::new(
                                "GCP Cloud SQL `authorized_networks` entry must have a non-empty `value` CIDR string",
                            ));
                        }
                    }
                }
            }
        }
        if rtype == "google_sql_database_instance" {
            if sql_gcp_nets.is_empty() {
                let cfg_pnet_refs = ctx.lookup_cfg_refs(res, "private_network");
                if !cfg_pnet_refs.is_empty() {
                    let sql_label = map_get(res, "address")
                        .filter(|v| v.is_truthy())
                        .or_else(|| map_get(res, "name").filter(|v| v.is_truthy()))
                        .map(Val::str_or_empty)
                        .unwrap_or_else(|| rtype.clone());
                    let net_canon = ctx.resolve_single_cfg_ref(
                        &cfg_pnet_refs,
                        &ctx.gcp_net_canon_set,
                        &ctx.gcp_net_base_to_canons,
                        &sql_label,
                        "private_network",
                        "GCP network",
                    )?;
                    sql_gcp_nets.insert(ctx.gcp_net_by_canon[&net_canon].clone());
                }
            }
            if !auth_net_cidrs.is_empty() || !sql_gcp_nets.is_empty() {
                per_gcp_sql_nets.push((auth_net_cidrs.clone(), sql_gcp_nets));
            }
        }
        if !auth_net_cidrs.is_empty() {
            if cidr_list_is_public(&auth_net_cidrs, false)? {
                publicly_accessible = true;
                res_public = true;
                has_public_ingress = true;
                if is_db {
                    public_db_exposed = true;
                }
            } else if cidr_list_is_broad_public(&auth_net_cidrs, false)? {
                has_broad_public_ingress = true;
                if is_db {
                    broad_public_db_exposed = true;
                }
            } else if cidr_list_is_external(&auth_net_cidrs, false)? && is_db {
                external_db_exposed = true;
            }
        }

        // Security group / firewall rules
        if AWS_SG_TYPES.contains(&rtype.as_str()) {
            let ingress_list: &[Val] = match map_get(&values, "ingress") {
                None => &[],
                Some(v) if !v.is_truthy() => &[],
                Some(Val::List(l)) => l.as_slice(),
                Some(_) => {
                    return Err(ConfigExtractError::new(
                        "AWS security group `ingress` must be a list",
                    ));
                }
            };
            let sg_key = TfContext::res_canon_addr(prefix, res);
            for rule_val in ingress_list {
                let Some(rule) = rule_val.as_map() else {
                    return Err(ConfigExtractError::new(
                        "AWS security group `ingress` entry must be a JSON object",
                    ));
                };
                reject_aws_ingress_prefix_lists(
                    rule,
                    &format!("AWS security group {} inline `ingress` rule", py_repr(&sg_key)),
                )?;
                let cidrs = rule_cidrs(rule)?;
                record_sg_cidrs(&sg_key, &cidrs, tf_sg_rule_touches_db(rule))?;
            }
        } else if rtype == "aws_security_group_rule" {
            let raw_rule_type = map_get(&values, "type");
            let rt_str = raw_rule_type
                .and_then(Val::as_str)
                .map(|s| s.trim().to_ascii_lowercase())
                .filter(|s| s == "ingress" || s == "egress")
                .ok_or_else(|| {
                    ConfigExtractError::new(format!(
                        "AWS security group rule `type` must be 'ingress' or 'egress', got {}",
                        raw_rule_type.map_or_else(|| "None".to_string(), Val::py_repr)
                    ))
                })?;
            if rt_str == "ingress" {
                let rule_label = map_get(res, "address")
                    .filter(|v| v.is_truthy())
                    .map(Val::str_or_empty)
                    .unwrap_or_else(|| rname.clone());
                reject_aws_ingress_prefix_lists(
                    &values,
                    &format!("AWS security group ingress rule {}", py_repr(&rule_label)),
                )?;
                let r_cidrs = rule_cidrs(&values)?;
                let touches_db = tf_sg_rule_touches_db(&values);
                for sg_key in ctx.resolve_rule_sg_keys(res, &values, &rname)? {
                    record_sg_cidrs(&sg_key, &r_cidrs, touches_db)?;
                }
            } else {
                let _ = ctx.resolve_rule_sg_keys(res, &values, &rname)?;
            }
        } else if rtype == "aws_vpc_security_group_egress_rule" {
            let _ = ctx.resolve_rule_sg_keys(res, &values, &rname)?;
        } else if rtype == "aws_vpc_security_group_ingress_rule" {
            let rule_label = map_get(res, "address")
                .filter(|v| v.is_truthy())
                .map(Val::str_or_empty)
                .unwrap_or_else(|| rname.clone());
            reject_aws_ingress_prefix_lists(
                &values,
                &format!("AWS VPC security group ingress rule {}", py_repr(&rule_label)),
            )?;
            let mut cidrs = Vec::new();
            for key in ["cidr_ipv4", "cidr_ipv6"] {
                if let Some(val) = map_get(&values, key).filter(|v| !matches!(v, Val::Null)) {
                    let Some(s) = val.as_str() else {
                        return Err(ConfigExtractError::new(format!(
                            "AWS VPC security group rule `{key}` must be a string, got {}",
                            val.py_type_name()
                        )));
                    };
                    if s.trim().is_empty() {
                        return Err(ConfigExtractError::new(format!(
                            "AWS VPC security group rule `{key}` cannot be empty"
                        )));
                    }
                    cidrs.push(s.trim().to_string());
                }
            }
            let touches_db = tf_sg_rule_touches_db(&values);
            for sg_key in ctx.resolve_rule_sg_keys(res, &values, &rname)? {
                record_sg_cidrs(&sg_key, &cidrs, touches_db)?;
            }
        } else if rtype == "aws_network_interface_sg_attachment" {
            let att_label = map_get(res, "address")
                .filter(|v| v.is_truthy())
                .map(Val::str_or_empty)
                .unwrap_or_else(|| rname.clone());
            let target_enis = ctx.resolve_eni_targets(
                res,
                map_get(&values, "network_interface_id"),
                "network_interface_id",
                true,
            )?;
            if target_enis.len() != 1 {
                return Err(ConfigExtractError::new(format!(
                    "Terraform resource {} `network_interface_id` resolved to {} targets (expected 1, fail-closed)",
                    py_repr(&att_label),
                    target_enis.len()
                )));
            }
            let eni_vpcs: HashSet<Option<String>> = target_enis
                .iter()
                .map(|ec| ctx.eni_vpc_by_canon.get(ec).cloned().unwrap_or(None))
                .collect();
            let eni_vpc = if eni_vpcs.len() == 1 {
                eni_vpcs.into_iter().next().flatten()
            } else {
                None
            };
            let target_sgs = if let Some(raw_att_sg) =
                map_get(&values, "security_group_id").filter(|v| !matches!(v, Val::Null))
            {
                if !ctx.is_rc_unknown(res, "security_group_id") {
                    let sgs = ctx.resolve_attached_sg_string(
                        raw_att_sg,
                        &att_label,
                        "security_group_id",
                        eni_vpc.as_deref(),
                    )?;
                    if sgs.len() != 1 {
                        let sorted_vec: Vec<String> = sgs.into_iter().collect();
                        return Err(ConfigExtractError::new(format!(
                            "Terraform resource {} `security_group_id` is ambiguous ({}) (fail-closed)",
                            py_repr(&att_label),
                            py_repr_list(&sorted_vec)
                        )));
                    }
                    sgs
                } else {
                    let single = ctx.resolve_single_cfg_ref(
                        &ctx.lookup_cfg_refs(res, "security_group_id"),
                        &ctx.sg_canon_set,
                        &ctx.sg_base_to_canons,
                        &att_label,
                        "security_group_id",
                        "security group",
                    )?;
                    [single].into_iter().collect()
                }
            } else {
                let single = ctx.resolve_single_cfg_ref(
                    &ctx.lookup_cfg_refs(res, "security_group_id"),
                    &ctx.sg_canon_set,
                    &ctx.sg_base_to_canons,
                    &att_label,
                    "security_group_id",
                    "security group",
                )?;
                [single].into_iter().collect()
            };
            for ec in target_enis {
                ctx.eni_sgs.entry(ec).or_default().extend(target_sgs.iter().cloned());
            }
        } else if rtype == "google_compute_firewall" {
            let fw_label = map_get(res, "address")
                .filter(|v| v.is_truthy())
                .map(Val::str_or_empty)
                .unwrap_or_else(|| rname.clone());
            let raw_fw_dir = map_get(&values, "direction").filter(|v| !matches!(v, Val::Null));
            let direction = match raw_fw_dir {
                None => "INGRESS".to_string(),
                Some(v) => {
                    let Some(s) = v.as_str() else {
                        return Err(ConfigExtractError::new(format!(
                            "GCP firewall {} `direction` must be a string, got {}",
                            py_repr(&fw_label),
                            v.py_type_name()
                        )));
                    };
                    if s.trim().is_empty() {
                        "INGRESS".to_string()
                    } else {
                        s.trim().to_ascii_uppercase()
                    }
                }
            };
            if direction != "INGRESS" && direction != "EGRESS" {
                return Err(ConfigExtractError::new(format!(
                    "GCP firewall {} `direction` must be 'INGRESS' or 'EGRESS', got {}",
                    py_repr(&fw_label),
                    raw_fw_dir.map_or_else(|| "None".to_string(), Val::py_repr)
                )));
            }
            let raw_disabled = map_get(&values, "disabled").filter(|v| !matches!(v, Val::Null));
            let is_disabled = match raw_disabled {
                None => false,
                Some(Val::Bool(b)) => *b,
                Some(v) => {
                    return Err(ConfigExtractError::new(format!(
                        "GCP firewall {} `disabled` must be a boolean, got {}",
                        py_repr(&fw_label),
                        v.py_type_name()
                    )));
                }
            };
            if direction == "INGRESS" {
                let mut src_lists: HashMap<&str, Vec<String>> = HashMap::new();
                for src_field in ["source_ranges", "source_tags", "source_service_accounts"] {
                    let mut cleaned_src = Vec::new();
                    if let Some(raw_src) = map_get(&values, src_field).filter(|v| !matches!(v, Val::Null)) {
                        let Some(l) = raw_src.as_list() else {
                            return Err(ConfigExtractError::new(format!(
                                "GCP firewall `{src_field}` must be a list, got {}",
                                raw_src.py_type_name()
                            )));
                        };
                        for entry in l {
                            match entry.as_str() {
                                Some(s) if !s.trim().is_empty() => cleaned_src.push(s.trim().to_string()),
                                _ => {
                                    return Err(ConfigExtractError::new(format!(
                                        "GCP firewall `{src_field}` entries must be non-empty strings"
                                    )));
                                }
                            }
                        }
                    }
                    src_lists.insert(src_field, cleaned_src);
                }
                let src_list = &src_lists["source_ranges"];
                parse_cidr_str_entries(src_list, false)?;
                let allows_val = map_get(&values, "allow").filter(|v| !matches!(v, Val::Null));
                if let Some(av) = allows_val {
                    if av.as_list().is_none() {
                        return Err(ConfigExtractError::new("GCP firewall `allow` must be a list"));
                    }
                }
                if let Some(Val::List(allows)) = allows_val {
                    if !allows.is_empty() && !is_disabled {
                        if src_list.is_empty()
                            && src_lists["source_tags"].is_empty()
                            && src_lists["source_service_accounts"].is_empty()
                        {
                            return Err(ConfigExtractError::new(format!(
                                "GCP INGRESS allow firewall {} is missing all of `source_ranges`, `source_tags`, and `source_service_accounts` (fail-closed)",
                                py_repr(&fw_label)
                            )));
                        }
                        let raw_fw_net = map_get(&values, "network").filter(|v| !matches!(v, Val::Null));
                        let fw_net = match raw_fw_net {
                            Some(rn)
                                if !ctx.is_rc_unknown(res, "network")
                                    && rn.as_str().is_none_or(|s| !s.trim().is_empty()) =>
                            {
                                canonical_gcp_network(Some(rn))?
                            }
                            _ => ctx.resolve_gcp_cfg_network(res, &fw_label)?,
                        };
                        let fw_key = format!("gcp_fw:{fw_net}");
                        let touches_db = allows.iter().any(|a| {
                            a.as_map().is_some_and(|am| {
                                let p = map_get(am, "protocol")
                                    .filter(|v| !matches!(v, Val::Null))
                                    .or_else(|| map_get(am, "IPProtocol"));
                                tf_check_firewall_ports(map_get(am, "ports"), p)
                            })
                        });
                        if !src_list.is_empty() {
                            record_sg_cidrs(&fw_key, src_list, touches_db)?;
                        }
                    }
                }
            }
        } else if matches!(
            rtype.as_str(),
            "azurerm_network_security_rule" | "azurerm_network_security_group"
        ) {
            let (rules_storage, nsg_key): (Vec<Val>, String) =
                if rtype == "azurerm_network_security_rule" {
                    (
                        vec![Val::Map(values.clone())],
                        ctx.resolve_azure_rule_nsg_key(res, &values, &rname)?,
                    )
                } else {
                    let raw_rules = map_get(&values, "security_rule");
                    let list = match raw_rules {
                        None => Vec::new(),
                        Some(v) if !v.is_truthy() => Vec::new(),
                        Some(Val::List(l)) => l.clone(),
                        Some(_) => {
                            return Err(ConfigExtractError::new(
                                "Azure NSG `security_rule` must be a list",
                            ));
                        }
                    };
                    (list, TfContext::res_canon_addr(prefix, res))
                };
            for r_val in &rules_storage {
                let Some(rule) = r_val.as_map() else {
                    return Err(ConfigExtractError::new(
                        "Azure NSG `security_rule` entry must be a JSON object",
                    ));
                };
                let (is_pub_rule, touches_db, cidr_prefixes) = extract_azure_nsg_rule(rule)?;
                if !cidr_prefixes.is_empty() {
                    record_sg_cidrs(&nsg_key, &cidr_prefixes, touches_db)?;
                }
                if is_pub_rule {
                    has_public_ingress = true;
                    public_sg_ids.insert(nsg_key.clone());
                    broad_public_sg_ids.insert(nsg_key.clone());
                    external_sg_ids.insert(nsg_key.clone());
                    if touches_db {
                        public_db_exposed = true;
                    }
                }
            }
        } else if rtype == "azurerm_subnet_network_security_group_association" {
            let sub_key = ctx.resolve_azure_single_target_key(
                res,
                map_get(&values, "subnet_id"),
                "subnet_id",
                &ctx.az_subnet_canon_set,
                &ctx.az_subnet_base_to_canons,
                &ctx.az_subnet_canonical_by_id,
                "azurerm_subnet.",
            )?;
            let assoc_nsg_key = ctx.resolve_azure_nsg_ref(
                res,
                &values,
                map_get(&values, "network_security_group_id"),
                "network_security_group_id",
                true,
            )?;
            let existing = az_subnet_nsgs.entry(sub_key.clone()).or_default();
            if !existing.is_empty() && !existing.contains(&assoc_nsg_key) {
                let mut combined = existing.clone();
                combined.insert(assoc_nsg_key);
                let vec: Vec<String> = combined.into_iter().collect();
                return Err(ConfigExtractError::new(format!(
                    "Azure subnet {} has multiple conflicting NSG associations ({}) (fail-closed)",
                    py_repr(&sub_key),
                    py_repr_list(&vec)
                )));
            }
            existing.insert(assoc_nsg_key);
        } else if rtype == "azurerm_network_interface_security_group_association" {
            let nic_key = ctx.resolve_azure_single_target_key(
                res,
                map_get(&values, "network_interface_id"),
                "network_interface_id",
                &ctx.az_nic_canon_set,
                &ctx.az_nic_base_to_canons,
                &ctx.az_nic_canonical_by_id,
                "azurerm_network_interface.",
            )?;
            let assoc_nsg_key = ctx.resolve_azure_nsg_ref(
                res,
                &values,
                map_get(&values, "network_security_group_id"),
                "network_security_group_id",
                true,
            )?;
            let existing = az_nic_nsgs.entry(nic_key.clone()).or_default();
            if !existing.is_empty() && !existing.contains(&assoc_nsg_key) {
                let mut combined = existing.clone();
                combined.insert(assoc_nsg_key);
                let vec: Vec<String> = combined.into_iter().collect();
                return Err(ConfigExtractError::new(format!(
                    "Azure NIC {} has multiple conflicting NSG associations ({}) (fail-closed)",
                    py_repr(&nic_key),
                    py_repr_list(&vec)
                )));
            }
            existing.insert(assoc_nsg_key);
        }

        // Attachment linking
        if rtype.starts_with("aws_")
            && !sg_rule_types.contains(&rtype.as_str())
            && rtype != "aws_network_interface_sg_attachment"
        {
            let attached_sgs_for_res = ctx.collect_attached_sgs(res, &values)?;
            if rtype == "aws_network_interface" {
                let eni_canon = TfContext::res_canon_addr(prefix, res);
                ctx.eni_sgs
                    .entry(eni_canon)
                    .or_default()
                    .extend(attached_sgs_for_res);
            } else if is_db {
                if !attached_sgs_for_res.is_empty() {
                    db_sg_refs.extend(attached_sgs_for_res.iter().cloned());
                    per_db_sg_refs.push(attached_sgs_for_res);
                }
            } else {
                let attached_enis_for_res = ctx.collect_attached_enis(res, &values, &rtype)?;
                if !attached_enis_for_res.is_empty() {
                    pending_non_db_with_enis.push((attached_sgs_for_res, attached_enis_for_res));
                } else if !attached_sgs_for_res.is_empty() {
                    per_non_db_sg_refs.push(attached_sgs_for_res);
                }
            }
        } else if rtype == "azurerm_subnet" {
            let sub_canon = TfContext::res_canon_addr(prefix, res);
            if map_get(&values, "network_security_group_id").is_some_and(|v| !matches!(v, Val::Null))
                || !ctx.lookup_cfg_refs(res, "network_security_group_id").is_empty()
            {
                let sub_nsg = ctx.resolve_azure_nsg_ref(
                    res,
                    &values,
                    map_get(&values, "network_security_group_id"),
                    "network_security_group_id",
                    true,
                )?;
                let existing = az_subnet_nsgs.entry(sub_canon.clone()).or_default();
                if !existing.is_empty() && !existing.contains(&sub_nsg) {
                    let mut combined = existing.clone();
                    combined.insert(sub_nsg);
                    let vec: Vec<String> = combined.into_iter().collect();
                    return Err(ConfigExtractError::new(format!(
                        "Azure subnet {} has multiple conflicting NSG references ({}) (fail-closed)",
                        py_repr(&sub_canon),
                        py_repr_list(&vec)
                    )));
                }
                existing.insert(sub_nsg);
            }
        } else if rtype == "azurerm_network_interface" {
            let nic_canon = TfContext::res_canon_addr(prefix, res);
            if map_get(&values, "network_security_group_id").is_some_and(|v| !matches!(v, Val::Null))
                || !ctx.lookup_cfg_refs(res, "network_security_group_id").is_empty()
            {
                let nic_nsg = ctx.resolve_azure_nsg_ref(
                    res,
                    &values,
                    map_get(&values, "network_security_group_id"),
                    "network_security_group_id",
                    true,
                )?;
                let existing = az_nic_nsgs.entry(nic_canon.clone()).or_default();
                if !existing.is_empty() && !existing.contains(&nic_nsg) {
                    let mut combined = existing.clone();
                    combined.insert(nic_nsg);
                    let vec: Vec<String> = combined.into_iter().collect();
                    return Err(ConfigExtractError::new(format!(
                        "Azure NIC {} has multiple conflicting NSG references ({}) (fail-closed)",
                        py_repr(&nic_canon),
                        py_repr_list(&vec)
                    )));
                }
                existing.insert(nic_nsg);
            }
            let az_ip_blks = as_dict_list(map_get(&values, "ip_configuration"));
            let mut any_missing_sub = false;
            for ip_blk in &az_ip_blks {
                let sid = map_get(ip_blk, "subnet_id").filter(|v| !matches!(v, Val::Null));
                if sid.is_some() {
                    let _ = ctx.resolve_azure_single_target_key(
                        res,
                        sid,
                        "ip_configuration.subnet_id",
                        &ctx.az_subnet_canon_set,
                        &ctx.az_subnet_base_to_canons,
                        &ctx.az_subnet_canonical_by_id,
                        "azurerm_subnet.",
                    )?;
                } else {
                    any_missing_sub = true;
                }
            }
            if (az_ip_blks.is_empty() || any_missing_sub) && !ctx.lookup_cfg_refs(res, "subnet_id").is_empty()
            {
                let _ = ctx.resolve_azure_single_target_key(
                    res,
                    None,
                    "ip_configuration.subnet_id",
                    &ctx.az_subnet_canon_set,
                    &ctx.az_subnet_base_to_canons,
                    &ctx.az_subnet_canonical_by_id,
                    "azurerm_subnet.",
                )?;
            }
        } else if rtype.starts_with("azurerm_") && is_db {
            let mut az_db_direct_nsgs = BTreeSet::new();
            let mut az_db_subnets = BTreeSet::new();
            if map_get(&values, "network_security_group_id").is_some_and(|v| !matches!(v, Val::Null))
                || !ctx.lookup_cfg_refs(res, "network_security_group_id").is_empty()
            {
                az_db_direct_nsgs.insert(ctx.resolve_azure_nsg_ref(
                    res,
                    &values,
                    map_get(&values, "network_security_group_id"),
                    "network_security_group_id",
                    true,
                )?);
            }
            for sub_f in ["delegated_subnet_id", "subnet_id"] {
                if map_get(&values, sub_f).is_some_and(|v| !matches!(v, Val::Null))
                    || !ctx.lookup_cfg_refs(res, sub_f).is_empty()
                {
                    az_db_subnets.insert(ctx.resolve_azure_single_target_key(
                        res,
                        map_get(&values, sub_f),
                        sub_f,
                        &ctx.az_subnet_canon_set,
                        &ctx.az_subnet_base_to_canons,
                        &ctx.az_subnet_canonical_by_id,
                        "azurerm_subnet.",
                    )?);
                }
            }
            if !az_db_direct_nsgs.is_empty() || !az_db_subnets.is_empty() {
                pending_az_db_subnets.push((az_db_direct_nsgs, az_db_subnets));
            }
        } else if rtype == "google_compute_instance" {
            let vm_label = map_get(res, "address")
                .filter(|v| v.is_truthy())
                .or_else(|| map_get(res, "name").filter(|v| v.is_truthy()))
                .map(Val::str_or_empty)
                .unwrap_or_else(|| rtype.clone());
            let mut gcp_vm_nets: BTreeSet<String> = BTreeSet::new();
            let vm_nics = as_dict_list(map_get(&values, "network_interface"));
            let mut needs_cfg_vm_net = vm_nics.is_empty();
            for nic in vm_nics {
                let raw_nic_net = map_get(nic, "network").filter(|v| !matches!(v, Val::Null));
                let raw_nic_sub = map_get(nic, "subnetwork").filter(|v| !matches!(v, Val::Null));
                if let Some(rn) = raw_nic_net {
                    if rn.as_str().is_none_or(|s| !s.trim().is_empty()) {
                        gcp_vm_nets.insert(canonical_gcp_network(Some(rn))?);
                        continue;
                    }
                }
                if let Some(Val::Str(rs)) = raw_nic_sub {
                    let s_sub = rs.trim().trim_end_matches('/');
                    if !s_sub.is_empty() {
                        let canon_sub = canonical_gcp_segment(
                            Some(&Val::Str(rs.clone())),
                            "subnetworks",
                            "",
                        )?;
                        if let Some(n) = ctx.gcp_subnet_to_net.get(s_sub) {
                            gcp_vm_nets.insert(n.clone());
                        } else if let Some(n) = ctx.gcp_subnet_to_net.get(&canon_sub) {
                            gcp_vm_nets.insert(n.clone());
                        } else {
                            needs_cfg_vm_net = true;
                        }
                        continue;
                    }
                }
                needs_cfg_vm_net = true;
            }
            if needs_cfg_vm_net {
                let cfg_vm_nets = ctx.lookup_cfg_refs(res, "network");
                if !cfg_vm_nets.is_empty() {
                    for nc in ctx.resolve_multi_cfg_refs(
                        &cfg_vm_nets,
                        &ctx.gcp_net_canon_set,
                        &ctx.gcp_net_base_to_canons,
                        &vm_label,
                        "network",
                        "GCP network",
                    )? {
                        gcp_vm_nets.insert(ctx.gcp_net_by_canon[&nc].clone());
                    }
                }
                let cfg_vm_subs = ctx.lookup_cfg_refs(res, "subnetwork");
                if !cfg_vm_subs.is_empty() {
                    for sc in ctx.resolve_multi_cfg_refs(
                        &cfg_vm_subs,
                        &ctx.gcp_subnet_canon_set,
                        &ctx.gcp_subnet_base_to_canons,
                        &vm_label,
                        "subnetwork",
                        "GCP subnetwork",
                    )? {
                        gcp_vm_nets.insert(ctx.gcp_subnet_to_net[&sc].clone());
                    }
                }
            }
            if !gcp_vm_nets.is_empty() {
                per_non_db_sg_refs.push(
                    gcp_vm_nets
                        .into_iter()
                        .map(|n| format!("gcp_fw:{n}"))
                        .collect(),
                );
            }
        }

        // Storage / DB encryption checks
        if let Some(se) = map_get(&values, "storage_encrypted") {
            if !matches!(se, Val::Bool(true)) {
                has_unencrypted_storage = true;
                res_encrypted = false;
            }
        } else if let Some(enc) = map_get(&values, "encrypted") {
            if !matches!(enc, Val::Bool(true)) {
                has_unencrypted_storage = true;
                res_encrypted = false;
            }
        } else if TF_STORAGE_TYPES.contains(&rtype.as_str()) && rtype != "aws_s3_bucket" {
            has_unencrypted_storage = true;
            res_encrypted = false;
        }

        for blk_key in ["root_block_device", "ebs_block_device"] {
            if let Some(Val::List(blks)) = map_get(&values, blk_key) {
                for blk_v in blks {
                    if let Some(blk) = blk_v.as_map() {
                        if matches!(map_get(blk, "encrypted"), Some(Val::Bool(false))) {
                            has_unencrypted_storage = true;
                            res_encrypted = false;
                        }
                    }
                }
            }
        }

        if TF_COUNT_TYPES.contains(&rtype.as_str()) || TF_STORAGE_TYPES.contains(&rtype.as_str()) {
            pool_rows.push((res_public, res_encrypted));
        }
    }

    // Stage 8: Post-loop aggregation
    for eni_attached_sgs in ctx.eni_sgs.values() {
        if !eni_attached_sgs.is_empty() {
            per_non_db_sg_refs.push(eni_attached_sgs.clone());
        }
    }
    for (direct_sgs, attached_enis) in pending_non_db_with_enis {
        let mut merged_res_sgs = direct_sgs;
        for ec in attached_enis {
            if let Some(es) = ctx.eni_sgs.get(&ec) {
                merged_res_sgs.extend(es.iter().cloned());
            }
        }
        if !merged_res_sgs.is_empty() {
            per_non_db_sg_refs.push(merged_res_sgs);
        }
    }
    for (direct_az_nsgs, attached_az_subs) in pending_az_db_subnets {
        let mut merged_az_db_nsgs = direct_az_nsgs;
        for sub_k in attached_az_subs {
            if let Some(ss) = az_subnet_nsgs.get(&sub_k) {
                merged_az_db_nsgs.extend(ss.iter().cloned());
            }
        }
        if !merged_az_db_nsgs.is_empty() {
            db_sg_refs.extend(merged_az_db_nsgs.iter().cloned());
            per_db_sg_refs.push(merged_az_db_nsgs);
        }
    }

    for (sql_auth_cidrs, sql_nets) in per_gcp_sql_nets {
        let mut combined_sql_cidrs = sql_auth_cidrs;
        for gnet in sql_nets {
            if let Some(list) = sg_db_cidrs.get(&format!("gcp_fw:{gnet}")) {
                combined_sql_cidrs.extend(list.iter().cloned());
            }
        }
        if !combined_sql_cidrs.is_empty() {
            if cidr_list_is_public(&combined_sql_cidrs, false)? {
                public_db_exposed = true;
                has_public_ingress = true;
            } else if cidr_list_is_broad_public(&combined_sql_cidrs, false)? {
                broad_public_db_exposed = true;
                has_broad_public_ingress = true;
            } else if cidr_list_is_external(&combined_sql_cidrs, false)? {
                external_db_exposed = true;
            }
        }
    }

    for (sg_key, cidrs) in &sg_all_cidrs {
        if cidr_list_is_public(cidrs, false)? {
            has_public_ingress = true;
            public_sg_ids.insert(sg_key.clone());
            broad_public_sg_ids.insert(sg_key.clone());
            external_sg_ids.insert(sg_key.clone());
        } else if cidr_list_is_broad_public(cidrs, false)? {
            has_broad_public_ingress = true;
            broad_public_sg_ids.insert(sg_key.clone());
            external_sg_ids.insert(sg_key.clone());
        } else if cidr_list_is_external(cidrs, false)? {
            external_sg_ids.insert(sg_key.clone());
        }
    }

    for cidrs in sg_db_cidrs.values() {
        if cidr_list_is_public(cidrs, false)? {
            public_db_exposed = true;
        } else if cidr_list_is_broad_public(cidrs, false)? {
            broad_public_db_exposed = true;
        } else if cidr_list_is_external(cidrs, false)? {
            external_db_exposed = true;
        }
    }

    if !public_sg_ids.is_disjoint(&db_sg_refs) {
        public_db_exposed = true;
    }
    if !broad_public_sg_ids.is_disjoint(&db_sg_refs) {
        broad_public_db_exposed = true;
    }
    if !external_sg_ids.is_disjoint(&db_sg_refs) {
        external_db_exposed = true;
    }

    for attached_sgs in per_db_sg_refs {
        let mut combined_db_cidrs = Vec::new();
        let mut combined_all_cidrs = Vec::new();
        for sg_ref in attached_sgs {
            if let Some(l) = sg_db_cidrs.get(&sg_ref) {
                combined_db_cidrs.extend(l.iter().cloned());
            }
            if let Some(l) = sg_all_cidrs.get(&sg_ref) {
                combined_all_cidrs.extend(l.iter().cloned());
            }
        }
        if !combined_db_cidrs.is_empty() {
            if cidr_list_is_public(&combined_db_cidrs, false)? {
                public_db_exposed = true;
            } else if cidr_list_is_broad_public(&combined_db_cidrs, false)? {
                broad_public_db_exposed = true;
            } else if cidr_list_is_external(&combined_db_cidrs, false)? {
                external_db_exposed = true;
            }
        }
        if !combined_all_cidrs.is_empty() {
            if cidr_list_is_public(&combined_all_cidrs, false)? {
                public_db_exposed = true;
                has_public_ingress = true;
            } else if cidr_list_is_broad_public(&combined_all_cidrs, false)? {
                broad_public_db_exposed = true;
                has_broad_public_ingress = true;
            } else if cidr_list_is_external(&combined_all_cidrs, false)? {
                external_db_exposed = true;
            }
        }
    }

    for attached_sgs in per_non_db_sg_refs {
        let mut combined_res_db_cidrs = Vec::new();
        let mut combined_res_all_cidrs = Vec::new();
        for sg_ref in attached_sgs {
            if let Some(l) = sg_db_cidrs.get(&sg_ref) {
                combined_res_db_cidrs.extend(l.iter().cloned());
            }
            if let Some(l) = sg_all_cidrs.get(&sg_ref) {
                combined_res_all_cidrs.extend(l.iter().cloned());
            }
        }
        if !combined_res_db_cidrs.is_empty() {
            if cidr_list_is_public(&combined_res_db_cidrs, false)? {
                public_db_exposed = true;
            } else if cidr_list_is_broad_public(&combined_res_db_cidrs, false)? {
                broad_public_db_exposed = true;
            } else if cidr_list_is_external(&combined_res_db_cidrs, false)? {
                external_db_exposed = true;
            }
        }
        if !combined_res_all_cidrs.is_empty() {
            if cidr_list_is_public(&combined_res_all_cidrs, false)? {
                has_public_ingress = true;
            } else if cidr_list_is_broad_public(&combined_res_all_cidrs, false)? {
                has_broad_public_ingress = true;
            }
        }
    }

    if public_db_exposed {
        broad_public_db_exposed = true;
        external_db_exposed = true;
        has_public_ingress = true;
        has_broad_public_ingress = true;
    }
    if broad_public_db_exposed {
        external_db_exposed = true;
        has_broad_public_ingress = true;
    }
    if has_public_ingress {
        has_broad_public_ingress = true;
    }

    // Stage 9: Deterministic instance / replica counts
    let mut sorted_groups: Vec<(GroupKey, Vec<Vec<(String, Val)>>)> = grouped.into_iter().collect();
    sorted_groups.sort_by(|a, b| {
        let ra = if a.0 .0.is_empty() {
            a.0 .2.clone()
        } else {
            format!("{}_{}", a.0 .0, a.0 .2)
        };
        let rb = if b.0 .0.is_empty() {
            b.0 .2.clone()
        } else {
            format!("{}_{}", b.0 .0, b.0 .2)
        };
        let da = dsl_ident(&ra).unwrap_or_default();
        let db = dsl_ident(&rb).unwrap_or_default();
        (da, &a.0 .0, &a.0 .1, &a.0 .2).cmp(&(db, &b.0 .0, &b.0 .1, &b.0 .2))
    });

    let mut used_count_idents: HashMap<String, String> = HashMap::new();
    let mut count_decls: Vec<(String, i64)> = Vec::new();
    for ((prefix, rtype, rname), res_list) in sorted_groups {
        let has_index = res_list
            .iter()
            .any(|r| map_get(r, "index").is_some_and(|v| !matches!(v, Val::Null)));
        let first_vals = ctx.effective_values(&res_list[0])?;
        let mut explicit_cnt: Option<i64> = None;
        if res_list.len() == 1 && !has_index {
            for attr in TF_COUNT_ATTRS {
                if let Some(v) = map_get(&first_vals, attr).filter(|v| !matches!(v, Val::Null)) {
                    let c_val = match v.as_int_strict() {
                        Some(n) if n >= 0 => match i64::try_from(n) {
                            Ok(i) => i,
                            Err(_) => {
                                return Err(ConfigExtractError::new(format!(
                                    "Terraform resource {} has count={n} exceeding max_replicas={max_replicas}",
                                    py_repr(&rname)
                                )));
                            }
                        },
                        _ => {
                            return Err(ConfigExtractError::new(format!(
                                "Terraform resource {} has invalid {attr}={}",
                                py_repr(&rname),
                                v.py_repr()
                            )));
                        }
                    };
                    explicit_cnt = Some(c_val);
                    break;
                }
            }
        }
        if !(has_index || explicit_cnt.is_some() || TF_COUNT_TYPES.contains(&rtype.as_str())) {
            continue;
        }
        let cnt = explicit_cnt.unwrap_or(res_list.len() as i64);
        if cnt > max_replicas {
            return Err(ConfigExtractError::new(format!(
                "Terraform resource {} has count={cnt} exceeding max_replicas={max_replicas}",
                py_repr(&rname)
            )));
        }
        let raw_ident = if prefix.is_empty() {
            rname.clone()
        } else {
            format!("{prefix}_{rname}")
        };
        let ident = register_ident(&raw_ident, &mut used_count_idents, "Terraform resource")?;
        count_decls.push((ident, cnt));
    }

    // Stage 10: DSL Output Formatting
    let mut used_dsl_vars: HashSet<String> = HashSet::new();
    let mut lines = render_header("terraform", max_replicas);
    lines.extend(bool_assume("has_public_ingress", has_public_ingress, Some(&mut used_dsl_vars))?);
    lines.extend(bool_assume(
        "has_broad_public_ingress",
        has_broad_public_ingress,
        Some(&mut used_dsl_vars),
    )?);
    lines.extend(bool_assume("public_db_exposed", public_db_exposed, Some(&mut used_dsl_vars))?);
    lines.extend(bool_assume(
        "broad_public_db_exposed",
        broad_public_db_exposed,
        Some(&mut used_dsl_vars),
    )?);
    lines.extend(bool_assume(
        "external_db_exposed",
        external_db_exposed,
        Some(&mut used_dsl_vars),
    )?);
    lines.extend(bool_assume(
        "has_unencrypted_storage",
        has_unencrypted_storage,
        Some(&mut used_dsl_vars),
    )?);
    lines.extend(bool_assume("publicly_accessible", publicly_accessible, Some(&mut used_dsl_vars))?);

    for (ident, cnt) in count_decls {
        lines.extend(int_assume(
            &format!("cfg_{ident}_count"),
            0,
            max_replicas,
            cnt,
            Some(&mut used_dsl_vars),
        )?);
    }

    if emit_pools && !pool_rows.is_empty() {
        lines.push(format!("pool resources {} {{", pool_rows.len()));
        lines.push("  public: bool".to_string());
        lines.push("  encrypted: bool".to_string());
        lines.push("}".to_string());
        for (idx, (res_pub, res_enc)) in pool_rows.iter().enumerate() {
            let pub_e = if *res_pub {
                format!("resources[{idx}].public")
            } else {
                format!("not resources[{idx}].public")
            };
            let enc_e = if *res_enc {
                format!("resources[{idx}].encrypted")
            } else {
                format!("not resources[{idx}].encrypted")
            };
            lines.push(format!("assume {pub_e} and {enc_e}"));
        }
    }

    let mut out = lines.join("\n");
    out.push('\n');
    Ok(out)
}

// Ported from the deleted Python-internal `_canonical_gcp_network` test (tests/test_config_extract.py,
// TerraformExtractorTest, Issue #137 P2a).
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gcp_network_name_self_link_and_url_canonicalize() {
        for net in [
            "default",
            "global/networks/default",
            "projects/p/global/networks/default",
            "https://www.googleapis.com/compute/v1/projects/p/global/networks/default",
        ] {
            let v = Val::Str(net.to_string());
            assert_eq!(canonical_gcp_network(Some(&v)).unwrap(), "default", "{net}");
        }
    }
}
