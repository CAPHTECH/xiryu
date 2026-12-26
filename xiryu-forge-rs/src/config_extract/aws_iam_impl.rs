//! Volatile BoDD Phase B implementation for [`AwsIamExtractor`] (Issue #404).
//!
//! Pure, zero-I/O composite AWS IAM evaluation and multi-hop privilege
//! escalation extraction from `xiryu-aws-iam/v1` YAML/JSON or Terraform plan
//! JSON [`Val`] trees, plus deterministic `config_policy`-compatible `.dsl`
//! rendering.

use std::collections::{BTreeMap, HashMap, VecDeque};

use super::aws_iam_spec::{
    AwsIamExtractError, AwsIamExtractor, AwsIamModel, IamEscalationEdgeKind, IamEscalationStep,
    IamEvalInputs, IamPrincipalFacts, AWS_IAM_SCHEMA_V1, MAX_REPORTED_IAM_HOPS,
    UNREACHABLE_IAM_HOPS_SENTINEL,
};
use super::yaml::{map_get, parse_json_no_dups, Val};
use super::{dsl_ident, py_repr, sanitize_comment};

const COMPUTE_LAUNCH_ACTIONS: &[&str] = &[
    "ec2:RunInstances",
    "lambda:CreateFunction",
    "ecs:RunTask",
];

const POLICY_MUTATION_ACTIONS: &[&str] = &[
    "iam:AttachRolePolicy",
    "iam:PutRolePolicy",
    "iam:CreatePolicyVersion",
    "iam:SetDefaultPolicyVersion",
    "iam:UpdateAssumeRolePolicy",
];

const MAX_TF_MODULE_DEPTH: usize = 64;

pub struct DefaultAwsIamExtractor;

#[derive(Debug, Clone)]
enum Effect {
    Allow,
    Deny,
}

#[derive(Debug, Clone)]
struct IamStatement {
    effect: Effect,
    actions: Vec<String>,
    resources: Vec<String>,
    principals_aws: Vec<String>,
    has_star_principal: bool,
}

#[derive(Debug, Clone)]
struct IamPolicyDoc {
    statements: Vec<IamStatement>,
}

#[derive(Debug, Clone)]
struct PrincipalDef {
    ident: String,
    arn: String,
    is_role: bool,
    policies: Vec<IamPolicyDoc>,
    trust_policy: Option<IamPolicyDoc>,
    permission_boundary: Option<IamPolicyDoc>,
}

fn contains_policy_variable(s: &str) -> bool {
    let mut rest = s;
    while let Some(idx) = rest.find("${") {
        let after = &rest[idx + 2..];
        if after.contains('}') {
            return true;
        }
        rest = after;
    }
    false
}

/// Iterative AWS IAM wildcard matcher supporting `*` and `?`.
fn aws_wildcard_match(pattern: &str, text: &str, case_insensitive: bool) -> bool {
    let p_owned;
    let t_owned;
    let (p, t) = if case_insensitive {
        p_owned = pattern.to_ascii_lowercase();
        t_owned = text.to_ascii_lowercase();
        (p_owned.as_bytes(), t_owned.as_bytes())
    } else {
        (pattern.as_bytes(), text.as_bytes())
    };
    let (mut pi, mut ti) = (0usize, 0usize);
    let mut star_pi: Option<usize> = None;
    let mut star_ti = 0usize;

    while ti < t.len() {
        if pi < p.len() && (p[pi] == b'?' || p[pi] == t[ti]) {
            pi += 1;
            ti += 1;
        } else if pi < p.len() && p[pi] == b'*' {
            star_pi = Some(pi);
            star_ti = ti;
            pi += 1;
        } else if let Some(sp) = star_pi {
            pi = sp + 1;
            star_ti += 1;
            ti = star_ti;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == b'*' {
        pi += 1;
    }
    pi == p.len()
}

fn parse_str_or_list(
    val: &Val,
    field: &str,
    ctx: &str,
) -> Result<Vec<String>, AwsIamExtractError> {
    let items = match val {
        Val::Str(s) => vec![s.clone()],
        Val::List(list) => {
            let mut out = Vec::with_capacity(list.len());
            for elem in list {
                let Some(s) = elem.as_str() else {
                    return Err(AwsIamExtractError::InvalidSchema(format!(
                        "{ctx}: {field} entries must be strings, got {}",
                        elem.py_type_name()
                    )));
                };
                out.push(s.to_string());
            }
            out
        }
        other => {
            return Err(AwsIamExtractError::InvalidSchema(format!(
                "{ctx}: {field} must be a string or list of strings, got {}",
                other.py_type_name()
            )));
        }
    };
    for s in &items {
        if contains_policy_variable(s) {
            return Err(AwsIamExtractError::UnsupportedPolicyVariable(format!(
                "{ctx}: {field} uses dynamic IAM policy variable {}, which is not modeled (fail-closed)",
                py_repr(s)
            )));
        }
    }
    Ok(items)
}

fn parse_principal_field(
    val: &Val,
    ctx: &str,
) -> Result<(Vec<String>, bool), AwsIamExtractError> {
    match val {
        Val::Str(s) => {
            if contains_policy_variable(s) {
                return Err(AwsIamExtractError::UnsupportedPolicyVariable(format!(
                    "{ctx}: Principal uses dynamic IAM policy variable {}, which is not modeled (fail-closed)",
                    py_repr(s)
                )));
            }
            let star = s == "*";
            Ok((vec![s.clone()], star))
        }
        Val::Map(entries) => {
            let mut aws = Vec::new();
            let mut star = false;
            for (k, v) in entries {
                let vals = parse_str_or_list(v, &format!("Principal.{k}"), ctx)?;
                if k == "AWS" {
                    if vals.iter().any(|s| s == "*") {
                        star = true;
                    }
                    aws.extend(vals);
                }
            }
            Ok((aws, star))
        }
        other => Err(AwsIamExtractError::InvalidSchema(format!(
            "{ctx}: Principal must be '*' or a mapping, got {}",
            other.py_type_name()
        ))),
    }
}

fn parse_policy_doc(val: &Val, ctx: &str, is_trust: bool) -> Result<IamPolicyDoc, AwsIamExtractError> {
    let Some(map) = val.as_map() else {
        return Err(AwsIamExtractError::InvalidSchema(format!(
            "{ctx}: IAM policy document must be a mapping/object"
        )));
    };
    let Some(stmt_val) = map_get(map, "Statement") else {
        return Err(AwsIamExtractError::InvalidSchema(format!(
            "{ctx}: IAM policy document is missing 'Statement'"
        )));
    };
    let raw_stmts: Vec<&Val> = match stmt_val {
        Val::List(items) => items.iter().collect(),
        Val::Map(_) => vec![stmt_val],
        other => {
            return Err(AwsIamExtractError::InvalidSchema(format!(
                "{ctx}: 'Statement' must be a list or mapping, got {}",
                other.py_type_name()
            )));
        }
    };

    let mut statements = Vec::with_capacity(raw_stmts.len());
    for (idx, sv) in raw_stmts.iter().enumerate() {
        let sctx = format!("{ctx} Statement[{idx}]");
        let Some(sm) = sv.as_map() else {
            return Err(AwsIamExtractError::InvalidSchema(format!(
                "{sctx}: statement must be a mapping/object"
            )));
        };
        if let Some(cond) = map_get(sm, "Condition") {
            if !matches!(cond, Val::Null) {
                return Err(AwsIamExtractError::UnsupportedCondition(format!(
                    "{sctx}: IAM 'Condition' clause is not modeled (fail-closed)"
                )));
            }
        }
        for forbidden in ["NotAction", "NotResource", "NotPrincipal"] {
            if let Some(fv) = map_get(sm, forbidden) {
                if !matches!(fv, Val::Null) {
                    return Err(AwsIamExtractError::InvalidSchema(format!(
                        "{sctx}: '{forbidden}' is not supported (fail-closed)"
                    )));
                }
            }
        }
        let effect = match map_get(sm, "Effect").and_then(Val::as_str) {
            Some("Allow") => Effect::Allow,
            Some("Deny") => Effect::Deny,
            Some(other) => {
                return Err(AwsIamExtractError::InvalidSchema(format!(
                    "{sctx}: Effect must be 'Allow' or 'Deny', got {}",
                    py_repr(other)
                )));
            }
            None => {
                return Err(AwsIamExtractError::InvalidSchema(format!(
                    "{sctx}: statement is missing string 'Effect'"
                )));
            }
        };
        let actions = match map_get(sm, "Action") {
            Some(av) => parse_str_or_list(av, "Action", &sctx)?,
            None => {
                return Err(AwsIamExtractError::InvalidSchema(format!(
                    "{sctx}: statement is missing 'Action'"
                )));
            }
        };
        let resources = match map_get(sm, "Resource") {
            Some(rv) => parse_str_or_list(rv, "Resource", &sctx)?,
            None if is_trust => vec!["*".to_string()],
            None => {
                return Err(AwsIamExtractError::InvalidSchema(format!(
                    "{sctx}: statement is missing 'Resource'"
                )));
            }
        };
        let (principals_aws, has_star_principal) = match map_get(sm, "Principal") {
            Some(pv) if !matches!(pv, Val::Null) => parse_principal_field(pv, &sctx)?,
            _ => (Vec::new(), false),
        };
        statements.push(IamStatement {
            effect,
            actions,
            resources,
            principals_aws,
            has_star_principal,
        });
    }
    Ok(IamPolicyDoc { statements })
}

fn parse_policy_json_attr(
    values: &[(String, Val)],
    attr: &str,
    ctx: &str,
    is_trust: bool,
) -> Result<Option<IamPolicyDoc>, AwsIamExtractError> {
    match map_get(values, attr) {
        None | Some(Val::Null) => Ok(None),
        Some(Val::Str(raw)) => {
            if raw.trim().is_empty() {
                return Ok(None);
            }
            let parsed = parse_json_no_dups(raw).map_err(|e| {
                AwsIamExtractError::InvalidSchema(format!("{ctx}.{attr}: invalid JSON ({e:?})"))
            })?;
            Ok(Some(parse_policy_doc(
                &parsed,
                &format!("{ctx}.{attr}"),
                is_trust,
            )?))
        }
        Some(Val::Map(_)) => Ok(Some(parse_policy_doc(
            match map_get(values, attr) {
                Some(v) => v,
                None => return Ok(None),
            },
            &format!("{ctx}.{attr}"),
            is_trust,
        )?)),
        Some(other) => Err(AwsIamExtractError::InvalidSchema(format!(
            "{ctx}.{attr}: expected JSON string or policy object, got {}",
            other.py_type_name()
        ))),
    }
}

fn eval_policies_action_resource(
    policies: &[IamPolicyDoc],
    action: &str,
    resource: &str,
) -> (bool, bool) {
    let mut allow = false;
    let mut deny = false;
    for pol in policies {
        for stmt in &pol.statements {
            let act_match = stmt
                .actions
                .iter()
                .any(|p| aws_wildcard_match(p, action, true));
            let res_match = stmt
                .resources
                .iter()
                .any(|p| aws_wildcard_match(p, resource, false));
            if act_match && res_match {
                match stmt.effect {
                    Effect::Allow => allow = true,
                    Effect::Deny => deny = true,
                }
            }
        }
    }
    (allow, deny)
}

fn eval_trust_policy(trust: &IamPolicyDoc, caller_arn: &str) -> (bool, bool) {
    let mut allow = false;
    let mut deny = false;
    for stmt in &trust.statements {
        let act_match = stmt
            .actions
            .iter()
            .any(|p| aws_wildcard_match(p, "sts:AssumeRole", true));
        let princ_match = stmt.has_star_principal
            || stmt
                .principals_aws
                .iter()
                .any(|p| aws_wildcard_match(p, caller_arn, false));
        if act_match && princ_match {
            match stmt.effect {
                Effect::Allow => allow = true,
                Effect::Deny => deny = true,
            }
        }
    }
    (allow, deny)
}

fn role_has_public_trust(trust: &IamPolicyDoc) -> bool {
    let mut allow = false;
    let mut deny = false;
    for stmt in &trust.statements {
        if !stmt.has_star_principal {
            continue;
        }
        let act_match = stmt
            .actions
            .iter()
            .any(|p| aws_wildcard_match(p, "sts:AssumeRole", true));
        if act_match {
            match stmt.effect {
                Effect::Allow => allow = true,
                Effect::Deny => deny = true,
            }
        }
    }
    allow && !deny
}

fn collect_tf_resources<'a>(
    module: &'a [(String, Val)],
    depth: usize,
    out: &mut Vec<&'a [(String, Val)]>,
) -> Result<(), AwsIamExtractError> {
    if depth > MAX_TF_MODULE_DEPTH {
        return Err(AwsIamExtractError::InvalidSchema(format!(
            "Terraform module nesting exceeds maximum depth of {MAX_TF_MODULE_DEPTH}"
        )));
    }
    if let Some(Val::List(resources)) = map_get(module, "resources") {
        for r in resources {
            if let Some(rm) = r.as_map() {
                out.push(rm);
            }
        }
    }
    if let Some(Val::List(children)) = map_get(module, "child_modules") {
        for child in children {
            if let Some(cm) = child.as_map() {
                collect_tf_resources(cm, depth + 1, out)?;
            }
        }
    }
    Ok(())
}

fn register_principal_ident(
    name: &str,
    arn: &str,
    used: &mut HashMap<String, String>,
) -> Result<String, AwsIamExtractError> {
    let ident = dsl_ident(name).map_err(|e| AwsIamExtractError::InvalidSchema(e.0))?;
    if let Some(prev) = used.get(&ident) {
        return Err(AwsIamExtractError::IdentCollision(format!(
            "IAM principal {} ({}) collides with {} (both sanitize to DSL identifier {})",
            py_repr(name),
            py_repr(arn),
            py_repr(prev),
            py_repr(&ident)
        )));
    }
    used.insert(ident.clone(), name.to_string());
    Ok(ident)
}

fn extract_v1(
    root: &[(String, Val)],
) -> Result<(Vec<PrincipalDef>, Vec<IamPolicyDoc>), AwsIamExtractError> {
    let mut scps = Vec::new();
    if let Some(scps_val) = map_get(root, "scps") {
        if !matches!(scps_val, Val::Null) {
            let Some(list) = scps_val.as_list() else {
                return Err(AwsIamExtractError::InvalidSchema(
                    "scps must be a list of IAM policy documents".to_string(),
                ));
            };
            for (idx, pv) in list.iter().enumerate() {
                scps.push(parse_policy_doc(pv, &format!("scps[{idx}]"), false)?);
            }
        }
    }

    let mut managed_policies: BTreeMap<String, IamPolicyDoc> = BTreeMap::new();
    if let Some(mp_val) = map_get(root, "managed_policies") {
        match mp_val {
            Val::Null => {}
            Val::Map(entries) => {
                for (k, v) in entries {
                    let doc = parse_policy_doc(v, &format!("managed_policies[{k}]"), false)?;
                    managed_policies.insert(k.clone(), doc);
                }
            }
            Val::List(items) => {
                for (idx, item) in items.iter().enumerate() {
                    let Some(m) = item.as_map() else {
                        return Err(AwsIamExtractError::InvalidSchema(format!(
                            "managed_policies[{idx}]: expected mapping"
                        )));
                    };
                    let key = map_get(m, "arn")
                        .and_then(Val::as_str)
                        .or_else(|| map_get(m, "name").and_then(Val::as_str))
                        .ok_or_else(|| {
                            AwsIamExtractError::InvalidSchema(format!(
                                "managed_policies[{idx}]: missing 'arn' or 'name'"
                            ))
                        })?;
                    let Some(pol_val) = map_get(m, "policy") else {
                        return Err(AwsIamExtractError::InvalidSchema(format!(
                            "managed_policies[{idx}]: missing 'policy'"
                        )));
                    };
                    let doc = parse_policy_doc(
                        pol_val,
                        &format!("managed_policies[{idx}].policy"),
                        false,
                    )?;
                    managed_policies.insert(key.to_string(), doc);
                }
            }
            other => {
                return Err(AwsIamExtractError::InvalidSchema(format!(
                    "managed_policies must be a mapping or list, got {}",
                    other.py_type_name()
                )));
            }
        }
    }

    let Some(princ_val) = map_get(root, "principals") else {
        return Err(AwsIamExtractError::InvalidSchema(
            "xiryu-aws-iam/v1 document is missing 'principals'".to_string(),
        ));
    };
    let Some(princ_list) = princ_val.as_list() else {
        return Err(AwsIamExtractError::InvalidSchema(
            "'principals' must be a list".to_string(),
        ));
    };

    let mut principals = Vec::with_capacity(princ_list.len());
    let mut used_idents: HashMap<String, String> = HashMap::new();

    for (idx, pv) in princ_list.iter().enumerate() {
        let ctx = format!("principals[{idx}]");
        let Some(pm) = pv.as_map() else {
            return Err(AwsIamExtractError::InvalidSchema(format!(
                "{ctx}: principal must be a mapping/object"
            )));
        };
        let Some(name) = map_get(pm, "name").and_then(Val::as_str) else {
            return Err(AwsIamExtractError::InvalidSchema(format!(
                "{ctx}: missing string 'name'"
            )));
        };
        if name.trim().is_empty() {
            return Err(AwsIamExtractError::InvalidSchema(format!(
                "{ctx}: 'name' must not be empty"
            )));
        }
        let Some(arn) = map_get(pm, "arn").and_then(Val::as_str) else {
            return Err(AwsIamExtractError::InvalidSchema(format!(
                "{ctx}: missing string 'arn'"
            )));
        };
        if arn.trim().is_empty() {
            return Err(AwsIamExtractError::InvalidSchema(format!(
                "{ctx}: 'arn' must not be empty"
            )));
        }
        let ident = register_principal_ident(name, arn, &mut used_idents)?;
        let ptype = map_get(pm, "type")
            .and_then(Val::as_str)
            .unwrap_or(if arn.contains(":role/") { "role" } else { "user" });
        let is_role = ptype == "role" || arn.contains(":role/");

        let mut policies = Vec::new();
        if let Some(pols_val) = map_get(pm, "policies") {
            if !matches!(pols_val, Val::Null) {
                let Some(plist) = pols_val.as_list() else {
                    return Err(AwsIamExtractError::InvalidSchema(format!(
                        "{ctx}: 'policies' must be a list"
                    )));
                };
                for (pi, pol) in plist.iter().enumerate() {
                    policies.push(parse_policy_doc(
                        pol,
                        &format!("{ctx}.policies[{pi}]"),
                        false,
                    )?);
                }
            }
        }

        if let Some(att_val) = map_get(pm, "attached_policies") {
            if !matches!(att_val, Val::Null) {
                let Some(alist) = att_val.as_list() else {
                    return Err(AwsIamExtractError::InvalidSchema(format!(
                        "{ctx}: 'attached_policies' must be a list of strings"
                    )));
                };
                for (ai, av) in alist.iter().enumerate() {
                    let Some(ref_key) = av.as_str() else {
                        return Err(AwsIamExtractError::InvalidSchema(format!(
                            "{ctx}.attached_policies[{ai}]: must be a string"
                        )));
                    };
                    let Some(doc) = managed_policies.get(ref_key) else {
                        return Err(AwsIamExtractError::UnresolvedReference(format!(
                            "{ctx}: unresolved attached policy reference {}",
                            py_repr(ref_key)
                        )));
                    };
                    policies.push(doc.clone());
                }
            }
        }

        let trust_policy = match map_get(pm, "trust_policy") {
            None | Some(Val::Null) => None,
            Some(tv) => Some(parse_policy_doc(tv, &format!("{ctx}.trust_policy"), true)?),
        };
        let permission_boundary = match map_get(pm, "permission_boundary") {
            None | Some(Val::Null) => None,
            Some(bv) => Some(parse_policy_doc(
                bv,
                &format!("{ctx}.permission_boundary"),
                false,
            )?),
        };

        principals.push(PrincipalDef {
            ident,
            arn: arn.to_string(),
            is_role,
            policies,
            trust_policy,
            permission_boundary,
        });
    }

    Ok((principals, scps))
}

fn extract_terraform_iam(
    root_module: &[(String, Val)],
) -> Result<(Vec<PrincipalDef>, Vec<IamPolicyDoc>, Option<String>), AwsIamExtractError> {
    let mut resources = Vec::new();
    collect_tf_resources(root_module, 0, &mut resources)?;

    let mut scps = Vec::new();
    let mut managed_policies: BTreeMap<String, IamPolicyDoc> = BTreeMap::new();
    let mut principals: Vec<PrincipalDef> = Vec::new();
    let mut role_by_name: BTreeMap<String, usize> = BTreeMap::new();
    let mut user_by_name: BTreeMap<String, usize> = BTreeMap::new();
    let mut group_policies: BTreeMap<String, Vec<IamPolicyDoc>> = BTreeMap::new();
    let mut used_idents: HashMap<String, String> = HashMap::new();

    // Pass 1: declarations (SCPs, managed policies, roles, users, groups).
    let mut inline_role_pols: Vec<(String, IamPolicyDoc, String)> = Vec::new();
    let mut inline_user_pols: Vec<(String, IamPolicyDoc, String)> = Vec::new();
    let mut inline_group_pols: Vec<(String, IamPolicyDoc, String)> = Vec::new();
    let mut role_attachments: Vec<(String, String, String)> = Vec::new();
    let mut user_attachments: Vec<(String, String, String)> = Vec::new();
    let mut group_attachments: Vec<(String, String, String)> = Vec::new();
    let mut group_memberships: Vec<(String, Vec<String>, String)> = Vec::new();
    let mut role_boundaries: Vec<(usize, String, String)> = Vec::new();

    for rm in &resources {
        let rtype = map_get(rm, "type").and_then(Val::as_str).unwrap_or("");
        let addr = map_get(rm, "address").and_then(Val::as_str).unwrap_or(rtype);
        let values = map_get(rm, "values").and_then(Val::as_map).unwrap_or(&[]);

        match rtype {
            "aws_organizations_policy" => {
                if let Some(doc) = parse_policy_json_attr(values, "content", addr, false)? {
                    scps.push(doc);
                }
            }
            "aws_iam_policy" => {
                if let Some(doc) = parse_policy_json_attr(values, "policy", addr, false)? {
                    if let Some(arn) = map_get(values, "arn").and_then(Val::as_str) {
                        managed_policies.insert(arn.to_string(), doc.clone());
                    }
                    if let Some(name) = map_get(values, "name").and_then(Val::as_str) {
                        managed_policies.entry(name.to_string()).or_insert(doc);
                    }
                }
            }
            "aws_iam_role" => {
                let name = map_get(values, "name")
                    .and_then(Val::as_str)
                    .or_else(|| map_get(rm, "name").and_then(Val::as_str))
                    .ok_or_else(|| {
                        AwsIamExtractError::InvalidSchema(format!(
                            "{addr}: aws_iam_role missing 'name'"
                        ))
                    })?;
                let arn = map_get(values, "arn")
                    .and_then(Val::as_str)
                    .map(ToString::to_string)
                    .unwrap_or_else(|| format!("arn:aws:iam::000000000000:role/{name}"));
                let ident = register_principal_ident(name, &arn, &mut used_idents)?;
                let trust_policy =
                    parse_policy_json_attr(values, "assume_role_policy", addr, true)?;
                let idx = principals.len();
                if let Some(b_arn) = map_get(values, "permissions_boundary").and_then(Val::as_str) {
                    if !b_arn.is_empty() {
                        role_boundaries.push((idx, b_arn.to_string(), addr.to_string()));
                    }
                }
                role_by_name.insert(name.to_string(), idx);
                principals.push(PrincipalDef {
                    ident,
                    arn,
                    is_role: true,
                    policies: Vec::new(),
                    trust_policy,
                    permission_boundary: None,
                });
            }
            "aws_iam_user" => {
                let name = map_get(values, "name")
                    .and_then(Val::as_str)
                    .or_else(|| map_get(rm, "name").and_then(Val::as_str))
                    .ok_or_else(|| {
                        AwsIamExtractError::InvalidSchema(format!(
                            "{addr}: aws_iam_user missing 'name'"
                        ))
                    })?;
                let arn = map_get(values, "arn")
                    .and_then(Val::as_str)
                    .map(ToString::to_string)
                    .unwrap_or_else(|| format!("arn:aws:iam::000000000000:user/{name}"));
                let ident = register_principal_ident(name, &arn, &mut used_idents)?;
                let idx = principals.len();
                user_by_name.insert(name.to_string(), idx);
                principals.push(PrincipalDef {
                    ident,
                    arn,
                    is_role: false,
                    policies: Vec::new(),
                    trust_policy: None,
                    permission_boundary: None,
                });
            }
            "aws_iam_group" => {
                if let Some(name) = map_get(values, "name")
                    .and_then(Val::as_str)
                    .or_else(|| map_get(rm, "name").and_then(Val::as_str))
                {
                    group_policies.entry(name.to_string()).or_default();
                }
            }
            "aws_iam_role_policy" => {
                let role = map_get(values, "role").and_then(Val::as_str).ok_or_else(|| {
                    AwsIamExtractError::InvalidSchema(format!(
                        "{addr}: aws_iam_role_policy missing 'role'"
                    ))
                })?;
                if let Some(doc) = parse_policy_json_attr(values, "policy", addr, false)? {
                    inline_role_pols.push((role.to_string(), doc, addr.to_string()));
                }
            }
            "aws_iam_user_policy" => {
                let user = map_get(values, "user").and_then(Val::as_str).ok_or_else(|| {
                    AwsIamExtractError::InvalidSchema(format!(
                        "{addr}: aws_iam_user_policy missing 'user'"
                    ))
                })?;
                if let Some(doc) = parse_policy_json_attr(values, "policy", addr, false)? {
                    inline_user_pols.push((user.to_string(), doc, addr.to_string()));
                }
            }
            "aws_iam_group_policy" => {
                let group = map_get(values, "group").and_then(Val::as_str).ok_or_else(|| {
                    AwsIamExtractError::InvalidSchema(format!(
                        "{addr}: aws_iam_group_policy missing 'group'"
                    ))
                })?;
                if let Some(doc) = parse_policy_json_attr(values, "policy", addr, false)? {
                    inline_group_pols.push((group.to_string(), doc, addr.to_string()));
                }
            }
            "aws_iam_role_policy_attachment" => {
                let role = map_get(values, "role").and_then(Val::as_str).ok_or_else(|| {
                    AwsIamExtractError::InvalidSchema(format!(
                        "{addr}: aws_iam_role_policy_attachment missing 'role'"
                    ))
                })?;
                let policy_arn = map_get(values, "policy_arn")
                    .and_then(Val::as_str)
                    .ok_or_else(|| {
                        AwsIamExtractError::InvalidSchema(format!(
                            "{addr}: aws_iam_role_policy_attachment missing 'policy_arn'"
                        ))
                    })?;
                role_attachments.push((role.to_string(), policy_arn.to_string(), addr.to_string()));
            }
            "aws_iam_user_policy_attachment" => {
                let user = map_get(values, "user").and_then(Val::as_str).ok_or_else(|| {
                    AwsIamExtractError::InvalidSchema(format!(
                        "{addr}: aws_iam_user_policy_attachment missing 'user'"
                    ))
                })?;
                let policy_arn = map_get(values, "policy_arn")
                    .and_then(Val::as_str)
                    .ok_or_else(|| {
                        AwsIamExtractError::InvalidSchema(format!(
                            "{addr}: aws_iam_user_policy_attachment missing 'policy_arn'"
                        ))
                    })?;
                user_attachments.push((user.to_string(), policy_arn.to_string(), addr.to_string()));
            }
            "aws_iam_group_policy_attachment" => {
                let group = map_get(values, "group").and_then(Val::as_str).ok_or_else(|| {
                    AwsIamExtractError::InvalidSchema(format!(
                        "{addr}: aws_iam_group_policy_attachment missing 'group'"
                    ))
                })?;
                let policy_arn = map_get(values, "policy_arn")
                    .and_then(Val::as_str)
                    .ok_or_else(|| {
                        AwsIamExtractError::InvalidSchema(format!(
                            "{addr}: aws_iam_group_policy_attachment missing 'policy_arn'"
                        ))
                    })?;
                group_attachments.push((
                    group.to_string(),
                    policy_arn.to_string(),
                    addr.to_string(),
                ));
            }
            "aws_iam_group_membership" => {
                let group = map_get(values, "group").and_then(Val::as_str).ok_or_else(|| {
                    AwsIamExtractError::InvalidSchema(format!(
                        "{addr}: aws_iam_group_membership missing 'group'"
                    ))
                })?;
                let users = match map_get(values, "users") {
                    Some(Val::List(list)) => list
                        .iter()
                        .filter_map(Val::as_str)
                        .map(ToString::to_string)
                        .collect(),
                    _ => Vec::new(),
                };
                group_memberships.push((group.to_string(), users, addr.to_string()));
            }
            _ => {}
        }
    }

    // Pass 2: resolve attachments and inline policies.
    for (idx, b_arn, addr) in role_boundaries {
        let Some(doc) = managed_policies.get(&b_arn) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved permissions_boundary policy {}",
                py_repr(&b_arn)
            )));
        };
        principals[idx].permission_boundary = Some(doc.clone());
    }

    for (role, doc, addr) in inline_role_pols {
        let Some(&idx) = role_by_name.get(&role) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved role reference {}",
                py_repr(&role)
            )));
        };
        principals[idx].policies.push(doc);
    }
    for (user, doc, addr) in inline_user_pols {
        let Some(&idx) = user_by_name.get(&user) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved user reference {}",
                py_repr(&user)
            )));
        };
        principals[idx].policies.push(doc);
    }
    for (group, doc, addr) in inline_group_pols {
        let Some(gpols) = group_policies.get_mut(&group) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved group reference {}",
                py_repr(&group)
            )));
        };
        gpols.push(doc);
    }
    for (role, policy_arn, addr) in role_attachments {
        let Some(&idx) = role_by_name.get(&role) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved role reference {}",
                py_repr(&role)
            )));
        };
        let Some(doc) = managed_policies.get(&policy_arn) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved policy_arn reference {}",
                py_repr(&policy_arn)
            )));
        };
        principals[idx].policies.push(doc.clone());
    }
    for (user, policy_arn, addr) in user_attachments {
        let Some(&idx) = user_by_name.get(&user) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved user reference {}",
                py_repr(&user)
            )));
        };
        let Some(doc) = managed_policies.get(&policy_arn) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved policy_arn reference {}",
                py_repr(&policy_arn)
            )));
        };
        principals[idx].policies.push(doc.clone());
    }
    for (group, policy_arn, addr) in group_attachments {
        let Some(gpols) = group_policies.get_mut(&group) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved group reference {}",
                py_repr(&group)
            )));
        };
        let Some(doc) = managed_policies.get(&policy_arn) else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved policy_arn reference {}",
                py_repr(&policy_arn)
            )));
        };
        gpols.push(doc.clone());
    }
    for (group, users, addr) in group_memberships {
        let Some(gpols) = group_policies.get(&group).cloned() else {
            return Err(AwsIamExtractError::UnresolvedReference(format!(
                "{addr}: unresolved group reference {}",
                py_repr(&group)
            )));
        };
        for u in users {
            let Some(&idx) = user_by_name.get(&u) else {
                return Err(AwsIamExtractError::UnresolvedReference(format!(
                    "{addr}: unresolved user reference {}",
                    py_repr(&u)
                )));
            };
            principals[idx].policies.extend(gpols.iter().cloned());
        }
    }

    let empty_reason = if principals.is_empty() {
        Some("Terraform plan contains no modeled AWS IAM principals".to_string())
    } else {
        None
    };

    Ok((principals, scps, empty_reason))
}

fn edge_rank(kind: &IamEscalationEdgeKind) -> u8 {
    match kind {
        IamEscalationEdgeKind::PolicyMutation => 0,
        IamEscalationEdgeKind::AssumeRole => 1,
        IamEscalationEdgeKind::PassRoleCompute => 2,
    }
}

fn edge_label(kind: &IamEscalationEdgeKind) -> &'static str {
    match kind {
        IamEscalationEdgeKind::AssumeRole => "assume_role",
        IamEscalationEdgeKind::PassRoleCompute => "pass_role_compute",
        IamEscalationEdgeKind::PolicyMutation => "policy_mutation",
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

impl AwsIamExtractor for DefaultAwsIamExtractor {
    fn evaluate_effective_allow(&self, inputs: &IamEvalInputs) -> bool {
        !inputs.identity_deny
            && !inputs.resource_deny
            && !inputs.scp_deny
            && !inputs.boundary_deny
            && (inputs.identity_allow || inputs.resource_allow)
            && (!inputs.scp_present || inputs.scp_allow)
            && (!inputs.boundary_present || inputs.boundary_allow)
    }

    fn extract_model(&self, doc: &Val) -> Result<AwsIamModel, AwsIamExtractError> {
        let Some(root) = doc.as_map() else {
            return Err(AwsIamExtractError::InvalidSchema(
                "AWS IAM document root must be a mapping/object".to_string(),
            ));
        };

        let (principals, scps, empty_reason) =
            if map_get(root, "schema").and_then(Val::as_str) == Some(AWS_IAM_SCHEMA_V1) {
                let (p, s) = extract_v1(root)?;
                (p, s, None)
            } else if let Some(pv) = map_get(root, "planned_values").and_then(Val::as_map) {
                if let Some(rm) = map_get(pv, "root_module").and_then(Val::as_map) {
                    extract_terraform_iam(rm)?
                } else {
                    return Err(AwsIamExtractError::InvalidSchema(
                        "Terraform plan is missing 'planned_values.root_module'".to_string(),
                    ));
                }
            } else {
                return Err(AwsIamExtractError::InvalidSchema(format!(
                    "expected schema {AWS_IAM_SCHEMA_V1} or Terraform plan JSON (planned_values.root_module)"
                )));
            };

        if let Some(reason) = empty_reason {
            return Ok(AwsIamModel {
                principals: Vec::new(),
                has_iam_admin_escalation: false,
                has_wildcard_admin_policy: false,
                has_unbounded_passrole: false,
                has_public_trust_policy: false,
                empty_reason: Some(reason),
                warnings: Vec::new(),
            });
        }

        let scp_present = !scps.is_empty();
        let eval_principal = |p: &PrincipalDef, action: &str, resource: &str| -> bool {
            let (id_allow, id_deny) = eval_policies_action_resource(&p.policies, action, resource);
            let (scp_allow, scp_deny) = if scp_present {
                eval_policies_action_resource(&scps, action, resource)
            } else {
                (false, false)
            };
            let (b_present, b_allow, b_deny) = match &p.permission_boundary {
                Some(bpol) => {
                    let (ba, bd) =
                        eval_policies_action_resource(std::slice::from_ref(bpol), action, resource);
                    (true, ba, bd)
                }
                None => (false, false, false),
            };
            self.evaluate_effective_allow(&IamEvalInputs {
                identity_allow: id_allow,
                identity_deny: id_deny,
                resource_allow: false,
                resource_deny: false,
                scp_present,
                scp_allow,
                scp_deny,
                boundary_present: b_present,
                boundary_allow: b_allow,
                boundary_deny: b_deny,
            })
        };

        let n = principals.len();
        let admin_node = n;
        let mut is_direct_admin = vec![false; n];
        let mut has_unbounded_passrole = vec![false; n];
        let mut has_public_trust = vec![false; n];
        let mut adj: Vec<Vec<(usize, IamEscalationEdgeKind)>> = vec![Vec::new(); n];

        let role_indices: Vec<usize> = principals
            .iter()
            .enumerate()
            .filter_map(|(i, p)| p.is_role.then_some(i))
            .collect();

        for (i, p) in principals.iter().enumerate() {
            is_direct_admin[i] = eval_principal(p, "*", "*");
            has_unbounded_passrole[i] = eval_principal(p, "iam:PassRole", "*");
            if p.is_role {
                if let Some(ref trust) = p.trust_policy {
                    has_public_trust[i] = role_has_public_trust(trust);
                }
            }

            // PolicyMutation -> virtual admin node (1 hop).
            let can_mutate = POLICY_MUTATION_ACTIONS.iter().any(|act| {
                eval_principal(p, act, "*")
                    || role_indices
                        .iter()
                        .any(|&ri| eval_principal(p, act, &principals[ri].arn))
            });
            if can_mutate {
                adj[i].push((admin_node, IamEscalationEdgeKind::PolicyMutation));
            }

            // Compute launch capability for PassRoleCompute.
            let can_launch_compute = COMPUTE_LAUNCH_ACTIONS
                .iter()
                .any(|act| eval_principal(p, act, "*"));

            for &ti in &role_indices {
                if ti == i {
                    continue;
                }
                let target = &principals[ti];

                // AssumeRole: caller allowed sts:AssumeRole on target AND target trust allows caller.
                if eval_principal(p, "sts:AssumeRole", &target.arn) {
                    if let Some(ref trust) = target.trust_policy {
                        let (t_allow, t_deny) = eval_trust_policy(trust, &p.arn);
                        if t_allow && !t_deny {
                            adj[i].push((ti, IamEscalationEdgeKind::AssumeRole));
                        }
                    }
                }

                // PassRoleCompute: caller allowed iam:PassRole on target AND compute launch action.
                if can_launch_compute && eval_principal(p, "iam:PassRole", &target.arn) {
                    adj[i].push((ti, IamEscalationEdgeKind::PassRoleCompute));
                }
            }
        }

        // Deterministic adjacency list order.
        for edges in &mut adj {
            edges.sort_by(|(t1, v1), (t2, v2)| {
                let n1 = if *t1 == admin_node {
                    "admin"
                } else {
                    principals[*t1].ident.as_str()
                };
                let n2 = if *t2 == admin_node {
                    "admin"
                } else {
                    principals[*t2].ident.as_str()
                };
                n1.cmp(n2).then_with(|| edge_rank(v1).cmp(&edge_rank(v2)))
            });
            edges.dedup_by(|(t1, v1), (t2, v2)| t1 == t2 && edge_rank(v1) == edge_rank(v2));
        }

        let mut facts = Vec::with_capacity(n);
        for start in 0..n {
            let p = &principals[start];
            let (can_escalate, min_hops, path) = if is_direct_admin[start] {
                (true, Some(0usize), Vec::new())
            } else {
                let mut queue: VecDeque<usize> = VecDeque::new();
                let mut visited = vec![false; n + 1];
                let mut parent: Vec<Option<(usize, IamEscalationEdgeKind)>> = vec![None; n + 1];
                let mut dist = vec![0usize; n + 1];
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
                            if *nxt == admin_node || is_direct_admin[*nxt] {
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
                            "admin".to_string()
                        } else {
                            principals[cur].ident.clone()
                        };
                        steps.push(IamEscalationStep {
                            from: principals[prev].ident.clone(),
                            via,
                            to: to_name,
                        });
                        cur = prev;
                    }
                    steps.reverse();
                    (true, Some(dist[g].min(MAX_REPORTED_IAM_HOPS)), steps)
                } else {
                    (false, None, Vec::new())
                }
            };

            facts.push(IamPrincipalFacts {
                ident: p.ident.clone(),
                arn: p.arn.clone(),
                is_direct_admin: is_direct_admin[start],
                can_escalate_to_admin: can_escalate,
                min_hops_to_admin: min_hops,
                escalation_path: path,
                has_wildcard_admin: is_direct_admin[start],
                has_unbounded_passrole: has_unbounded_passrole[start],
                has_public_trust: has_public_trust[start],
            });
        }

        facts.sort_by(|a, b| a.ident.cmp(&b.ident));

        let has_iam_admin_escalation = facts.iter().any(|p| p.can_escalate_to_admin);
        let has_wildcard_admin_policy = facts.iter().any(|p| p.has_wildcard_admin);
        let any_unbounded_passrole = facts.iter().any(|p| p.has_unbounded_passrole);
        let has_public_trust_policy = facts.iter().any(|p| p.has_public_trust);

        Ok(AwsIamModel {
            principals: facts,
            has_iam_admin_escalation,
            has_wildcard_admin_policy,
            has_unbounded_passrole: any_unbounded_passrole,
            has_public_trust_policy,
            empty_reason: None,
            warnings: Vec::new(),
        })
    }

    fn render_dsl(&self, model: &AwsIamModel, source_label: &str) -> String {
        let mut lines = Vec::new();
        lines.push(sanitize_comment(&format!(
            "# Generated by xiryu domain extract aws_iam {source_label}"
        )));

        push_bool(
            &mut lines,
            "has_iam_admin_escalation",
            model.has_iam_admin_escalation,
        );
        push_bool(
            &mut lines,
            "has_wildcard_admin_policy",
            model.has_wildcard_admin_policy,
        );
        push_bool(
            &mut lines,
            "has_unbounded_passrole",
            model.has_unbounded_passrole,
        );
        push_bool(
            &mut lines,
            "has_public_trust_policy",
            model.has_public_trust_policy,
        );

        let hi = i64::try_from(UNREACHABLE_IAM_HOPS_SENTINEL).unwrap_or(8);
        for p in &model.principals {
            let id = &p.ident;
            push_bool(
                &mut lines,
                &format!("iam_{id}_no_admin_escalation"),
                !p.can_escalate_to_admin,
            );
            push_bool(
                &mut lines,
                &format!("iam_{id}_direct_admin"),
                p.is_direct_admin,
            );
            push_bool(
                &mut lines,
                &format!("iam_{id}_has_wildcard_admin"),
                p.has_wildcard_admin,
            );
            push_bool(
                &mut lines,
                &format!("iam_{id}_has_unbounded_passrole"),
                p.has_unbounded_passrole,
            );
            push_bool(
                &mut lines,
                &format!("iam_{id}_has_public_trust"),
                p.has_public_trust,
            );
            let hops_val = p
                .min_hops_to_admin
                .and_then(|h| i64::try_from(h).ok())
                .unwrap_or(hi)
                .clamp(0, hi);
            push_int(
                &mut lines,
                &format!("iam_{id}_min_hops_to_admin"),
                0,
                hi,
                hops_val,
            );
            if p.can_escalate_to_admin {
                let desc = if p.escalation_path.is_empty() {
                    "direct admin (0 hops)".to_string()
                } else {
                    p.escalation_path
                        .iter()
                        .map(|step| format!("{} --[{}]--> {}", step.from, edge_label(&step.via), step.to))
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
