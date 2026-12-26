//! Infrastructure configuration extractors (`compose`, `k8s`, `terraform`) lowering to `.dsl`.
//! Canonical implementation (ported from the pure-Python `config_extract.py`, deleted in Issue #137 P2a); zero external dependencies.

pub mod aws_iam_impl;
pub mod aws_iam_spec;
pub mod cidr;
pub mod compose_k8s;
pub mod k8s_rbac_impl;
pub mod k8s_rbac_spec;
pub mod openapi_impl;
pub mod openapi_spec;
pub mod terraform;
pub mod yaml;

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt;
use std::io::Read as _;
use std::path::PathBuf;
use std::process::ExitCode;

use crate::json::Json;

use self::aws_iam_impl::DefaultAwsIamExtractor;
use self::aws_iam_spec::{AwsIamExtractor, AWS_IAM_SCHEMA_V1};
use self::compose_k8s::{
    extract_compose, extract_k8s, is_k8s_recognized_kind, normalize_ignore_kinds, K8sExtractOutput,
};
use self::k8s_rbac_impl::DefaultK8sRbacExtractor;
use self::k8s_rbac_spec::{
    K8sRbacExtractOptions, K8sRbacExtractor, K8S_RBAC_KINDS, K8S_RBAC_LIST_KINDS,
};
use self::openapi_impl::DefaultOpenApiExtractor;
use self::openapi_spec::OpenApiExtractor;
use self::terraform::extract_terraform;
use self::yaml::{map_get, parse_json_no_dups, parse_yaml_docs, JsonErr, Val};

pub const SUPPORTED_FORMATS: [&str; 7] = [
    "auto",
    "aws_iam",
    "compose",
    "k8s",
    "k8s_rbac",
    "openapi",
    "terraform",
];

pub const DB_PORTS: &[i64] = &[
    1433, 1521, 3306, 5432, 5984, 6379, 9042, 9200, 11211, 26257, 27017,
];

const DSL_RESERVED_WORDS: &[&str] = &[
    // Core boolean / expression keywords
    "not", "and", "or", "next", "unchanged", "true", "false",
    // Clause keywords
    "when", "set", "clear", "inc", "dec", "reset", "record", "clear_record", "do",
    "enqueue", "dequeue", "drop", "duplicate",
    // Canonical directives
    "mode", "steps", "states", "initial", "roles", "user", "records", "flags",
    "var", "counter", "int", "enum", "init", "assume", "deny", "transition",
    "action", "trans", "forbid", "eventually", "always_eventually", "fair",
    "weak_fair", "strong_fair", "include", "pool", "queue", "bag",
    // Special built-ins & template keywords
    "state", "none", "actor", "has_role", "horizon", "rule", "by", "in",
    "forall", "exists", "count", "cap", "of", "empty", "full", "len", "head",
    "contains", "has", "bool",
    // Standard template property macros
    "never", "invariant", "reachable", "leads_to",
    "forbid_state", "forbid_flag", "require_before", "separate",
    "eventually_state", "eventually_reach",
    "forbid_public_db", "forbid_broad_public_db", "forbid_external_db",
    "require_auth", "require_encryption", "require_healthy",
    "no_single_point_of_failure",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigExtractError(pub String);

impl ConfigExtractError {
    pub fn new(msg: impl Into<String>) -> Self {
        Self(msg.into())
    }
}

impl fmt::Display for ConfigExtractError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ConfigExtractError {}

pub use crate::py_text::py_repr;

pub fn py_repr_list(items: &[String]) -> String {
    let parts: Vec<String> = items.iter().map(|s| py_repr(s)).collect();
    format!("[{}]", parts.join(", "))
}

pub fn validate_raw_name(name: &str, kind: &str) -> Result<(), ConfigExtractError> {
    for ch in name.chars() {
        let cp = ch as u32;
        if cp < 32 || cp == 127 || (0x80..=0x9f).contains(&cp) || ch == '\u{2028}' || ch == '\u{2029}'
        {
            return Err(ConfigExtractError::new(format!(
                "{kind} {} contains disallowed control or newline characters",
                py_repr(name)
            )));
        }
    }
    Ok(())
}

pub fn sanitize_comment(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut in_bad = false;
    for ch in text.chars() {
        let cp = ch as u32;
        if cp < 32 || (0x7f..=0x9f).contains(&cp) || ch == '\u{2028}' || ch == '\u{2029}' {
            if !in_bad {
                out.push(' ');
                in_bad = true;
            }
        } else {
            in_bad = false;
            out.push(ch);
        }
    }
    out.trim().to_string()
}

pub fn dsl_ident(name: &str) -> Result<String, ConfigExtractError> {
    validate_raw_name(name, "identifier source")?;
    let mut cleaned = String::with_capacity(name.len());
    let mut last_us = true;
    for ch in name.to_ascii_lowercase().chars() {
        if ch.is_ascii_alphanumeric() {
            cleaned.push(ch);
            last_us = false;
        } else if !last_us {
            cleaned.push('_');
            last_us = true;
        }
    }
    while cleaned.ends_with('_') {
        cleaned.pop();
    }
    if cleaned.is_empty() {
        cleaned = "item".to_string();
    }
    if cleaned.as_bytes()[0].is_ascii_digit() {
        cleaned = format!("n_{cleaned}");
    }
    if DSL_RESERVED_WORDS.contains(&cleaned.as_str()) {
        cleaned.push_str("_id");
    }
    Ok(cleaned)
}

pub fn register_ident(
    raw_name: &str,
    used: &mut HashMap<String, String>,
    kind: &str,
) -> Result<String, ConfigExtractError> {
    let ident = dsl_ident(raw_name)?;
    if let Some(prev) = used.get(&ident) {
        return Err(ConfigExtractError::new(format!(
            "{kind} name {} collides with {} (both sanitize to DSL identifier {})",
            py_repr(raw_name),
            py_repr(prev),
            py_repr(&ident),
        )));
    }
    used.insert(ident.clone(), raw_name.to_string());
    Ok(ident)
}

pub fn validate_max_replicas(max_replicas: i64) -> Result<(), ConfigExtractError> {
    if max_replicas < 1 {
        return Err(ConfigExtractError::new(format!(
            "max_replicas must be a positive integer, got {max_replicas}"
        )));
    }
    Ok(())
}

pub fn bool_assume(
    name: &str,
    value: bool,
    used_vars: Option<&mut HashSet<String>>,
) -> Result<Vec<String>, ConfigExtractError> {
    if let Some(vars) = used_vars {
        if !vars.insert(name.to_string()) {
            return Err(ConfigExtractError::new(format!(
                "generated DSL identifier {} collides with an existing declaration",
                py_repr(name)
            )));
        }
    }
    let assume_line = if value {
        format!("assume {name}")
    } else {
        format!("assume not {name}")
    };
    Ok(vec![format!("var {name}"), assume_line])
}

pub fn int_assume(
    name: &str,
    lo: i64,
    hi: i64,
    value: i64,
    used_vars: Option<&mut HashSet<String>>,
) -> Result<Vec<String>, ConfigExtractError> {
    if let Some(vars) = used_vars {
        if !vars.insert(name.to_string()) {
            return Err(ConfigExtractError::new(format!(
                "generated DSL identifier {} collides with an existing declaration",
                py_repr(name)
            )));
        }
    }
    Ok(vec![
        format!("int {name} {lo}..{hi}"),
        format!("assume {name} == {value}"),
    ])
}

pub fn render_header(fmt: &str, max_replicas: i64) -> Vec<String> {
    vec![
        sanitize_comment(&format!("# Generated by xiryu domain extract {fmt} <file>")),
        format!("# max_replicas: {max_replicas}"),
    ]
}

pub fn try_parse_json_or_yaml(text: &str) -> Result<Vec<Val>, ConfigExtractError> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let stripped = text.trim_start();
    if stripped.starts_with('{') || stripped.starts_with('[') {
        match parse_json_no_dups(text) {
            Ok(val) => return Ok(vec![val]),
            Err(JsonErr::DuplicateKey(k)) => {
                return Err(ConfigExtractError::new(format!(
                    "JSON parse error: duplicate object key {}",
                    py_repr(&k)
                )));
            }
            Err(JsonErr::Syntax { line, msg }) => {
                // Not JSON: it may still be a YAML flow mapping/sequence. If YAML refuses it as well,
                // report the JSON error first (the input looks like JSON, e.g. a Terraform plan).
                return parse_yaml_docs(text).map_err(|yaml_err| {
                    ConfigExtractError::new(format!(
                        "JSON parse error at line {line}: {msg} (not YAML either: {yaml_err})"
                    ))
                });
            }
        }
    }
    parse_yaml_docs(text)
}

fn is_k8s_doc(doc: &Val) -> bool {
    let Some(entries) = doc.as_map() else {
        return false;
    };
    let kind = map_get(entries, "kind").and_then(Val::as_str);
    let api_ver = map_get(entries, "apiVersion").and_then(Val::as_str);
    if kind.is_some() && api_ver.is_some() {
        return true;
    }
    if let Some(k) = kind {
        if is_k8s_recognized_kind(k)
            && (map_get(entries, "metadata").is_some()
                || map_get(entries, "items").is_some()
                || map_get(entries, "spec").is_some())
        {
            return true;
        }
    }
    false
}

fn is_k8s_rbac_doc(doc: &Val) -> bool {
    let Some(entries) = doc.as_map() else {
        return false;
    };
    let Some(kind) = map_get(entries, "kind").and_then(Val::as_str) else {
        return false;
    };
    K8S_RBAC_KINDS.contains(&kind) || K8S_RBAC_LIST_KINDS.contains(&kind)
}

pub fn extract_k8s_rbac_with_options(
    text: &str,
    label: &str,
    skip_unmodeled_kinds: bool,
) -> Result<K8sExtractOutput, ConfigExtractError> {
    let docs = try_parse_json_or_yaml(text)?;
    let opts = K8sRbacExtractOptions {
        skip_unmodeled_kinds,
    };
    let extractor = DefaultK8sRbacExtractor;
    let model = extractor
        .extract_model(&docs, &opts)
        .map_err(|e| ConfigExtractError::new(e.to_string()))?;
    let source = if label.is_empty() { "k8s_rbac" } else { label };
    let dsl = if model.empty_reason.is_some() {
        String::new()
    } else {
        extractor.render_dsl(&model, source)
    };
    Ok(K8sExtractOutput {
        dsl,
        warnings: model.warnings,
        unmodeled_kinds: model.unmodeled_kinds,
        empty_reason: model.empty_reason,
    })
}

pub fn extract_aws_iam_with_options(
    text: &str,
    label: &str,
) -> Result<K8sExtractOutput, ConfigExtractError> {
    let docs = try_parse_json_or_yaml(text)?;
    let non_null: Vec<&Val> = docs.iter().filter(|d| !matches!(d, Val::Null)).collect();
    if non_null.len() != 1 {
        return Err(ConfigExtractError::new(format!(
            "expected exactly one AWS IAM document, found {}",
            non_null.len()
        )));
    }
    let extractor = DefaultAwsIamExtractor;
    let model = extractor
        .extract_model(non_null[0])
        .map_err(|e| ConfigExtractError::new(e.to_string()))?;
    let source = if label.is_empty() { "aws_iam" } else { label };
    let dsl = if model.empty_reason.is_some() {
        String::new()
    } else {
        extractor.render_dsl(&model, source)
    };
    Ok(K8sExtractOutput {
        dsl,
        warnings: model.warnings,
        unmodeled_kinds: BTreeMap::new(),
        empty_reason: model.empty_reason,
    })
}

pub fn detect_format(text: &str, filename: &str) -> Result<String, ConfigExtractError> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let file_hint = if filename.is_empty() {
        String::new()
    } else {
        format!(" for {}", py_repr(filename))
    };
    if text.trim().is_empty() {
        return Err(ConfigExtractError::new(format!(
            "cannot detect config format{file_hint}: empty input"
        )));
    }

    let docs = try_parse_json_or_yaml(text)?;
    let non_null: Vec<&Val> = docs.iter().filter(|d| !matches!(d, Val::Null)).collect();
    if non_null.is_empty() {
        return Err(ConfigExtractError::new(format!(
            "cannot detect config format{file_hint}: no config documents found"
        )));
    }

    if non_null.len() == 1 {
        if let Some(root) = non_null[0].as_map() {
            if map_get(root, "schema").and_then(Val::as_str) == Some(AWS_IAM_SCHEMA_V1) {
                return Ok("aws_iam".to_string());
            }
            if map_get(root, "openapi").is_some() || map_get(root, "swagger").is_some() {
                return Ok("openapi".to_string());
            }
            if let Some(pv) = map_get(root, "planned_values").and_then(Val::as_map) {
                if map_get(pv, "root_module").and_then(Val::as_map).is_some() {
                    return Ok("terraform".to_string());
                }
            }
            if map_get(root, "terraform_version").is_some()
                && map_get(root, "planned_values").is_some()
            {
                return Ok("terraform".to_string());
            }
        }
    }

    if non_null.iter().any(|d| is_k8s_doc(d)) {
        return Ok("k8s".to_string());
    }

    if non_null.iter().any(|d| is_k8s_rbac_doc(d)) {
        return Ok("k8s_rbac".to_string());
    }

    if non_null.len() == 1 {
        if let Some(root) = non_null[0].as_map() {
            if let Some(svcs) = map_get(root, "services").and_then(Val::as_map) {
                if !svcs.is_empty() {
                    return Ok("compose".to_string());
                }
            }
        }
    }

    Err(ConfigExtractError::new(format!(
        "cannot detect config format{file_hint}: expected Docker Compose (`services:`), Kubernetes manifest (`apiVersion`/`kind`), OpenAPI (`openapi:`), AWS IAM (`schema: {AWS_IAM_SCHEMA_V1}`), or Terraform plan JSON (`planned_values.root_module`)"
    )))
}

pub fn extract_config_with_warnings(
    text: &str,
    fmt: &str,
    filename: &str,
    max_replicas: i64,
    emit_pools: bool,
    ignore_kinds: &[String],
) -> Result<(String, Vec<String>), ConfigExtractError> {
    if !SUPPORTED_FORMATS.contains(&fmt) {
        return Err(ConfigExtractError::new(format!(
            "unsupported config format {} (expected one of: {})",
            py_repr(fmt),
            SUPPORTED_FORMATS.join(", ")
        )));
    }
    validate_max_replicas(max_replicas)?;
    let has_ignore_kinds = !ignore_kinds.is_empty();
    if fmt != "auto" && fmt != "k8s" && has_ignore_kinds {
        return Err(ConfigExtractError::new(format!(
            "--ignore-kind is only supported for 'k8s' format, got {}",
            py_repr(fmt)
        )));
    }
    let actual_fmt = if fmt == "auto" {
        detect_format(text, filename)?
    } else {
        fmt.to_string()
    };
    if actual_fmt != "k8s" && has_ignore_kinds {
        return Err(ConfigExtractError::new(format!(
            "--ignore-kind is only supported for 'k8s' format, detected {}",
            py_repr(&actual_fmt)
        )));
    }
    match actual_fmt.as_str() {
        "aws_iam" => {
            let out = extract_aws_iam_with_options(text, filename)?;
            if let Some(reason) = out.empty_reason {
                return Err(ConfigExtractError::new(reason));
            }
            Ok((out.dsl, out.warnings))
        }
        "compose" => Ok((extract_compose(text, max_replicas, emit_pools)?, Vec::new())),
        "k8s" => extract_k8s(text, max_replicas, emit_pools, ignore_kinds),
        "k8s_rbac" => {
            let out = extract_k8s_rbac_with_options(text, filename, false)?;
            if let Some(reason) = out.empty_reason {
                return Err(ConfigExtractError::new(reason));
            }
            Ok((out.dsl, out.warnings))
        }
        "openapi" => {
            let docs = try_parse_json_or_yaml(text)?;
            let non_null: Vec<&Val> = docs.iter().filter(|d| !matches!(d, Val::Null)).collect();
            if non_null.len() != 1 {
                return Err(ConfigExtractError::new(format!(
                    "expected exactly one OpenAPI document, found {}",
                    non_null.len()
                )));
            }
            let model = DefaultOpenApiExtractor
                .extract_model(non_null[0])
                .map_err(|e| ConfigExtractError::new(e.to_string()))?;
            let label = if filename.is_empty() {
                "openapi"
            } else {
                filename
            };
            Ok((
                DefaultOpenApiExtractor.render_dsl(&model, label),
                model.warnings,
            ))
        }
        "terraform" => Ok((extract_terraform(text, max_replicas, emit_pools)?, Vec::new())),
        other => Err(ConfigExtractError::new(format!(
            "unsupported config format {}",
            py_repr(other)
        ))),
    }
}

fn err_config_extract(msg: impl Into<String>) -> (bool, Json) {
    (
        false,
        Json::Object(vec![
            ("ok".to_string(), Json::Bool(false)),
            (
                "error_kind".to_string(),
                Json::Str("config_extract".to_string()),
            ),
            ("message".to_string(), Json::Str(msg.into())),
        ]),
    )
}

fn json_py_repr(v: &Json) -> String {
    match v {
        Json::Null => "None".to_string(),
        Json::Bool(true) => "True".to_string(),
        Json::Bool(false) => "False".to_string(),
        Json::Int(n) => n.to_string(),
        Json::Float(n) => format!("{n}"),
        Json::Str(s) => py_repr(s),
        Json::Array(arr) => {
            let parts: Vec<String> = arr.iter().map(json_py_repr).collect();
            format!("[{}]", parts.join(", "))
        }
        Json::Object(entries) => {
            let parts: Vec<String> = entries
                .iter()
                .map(|(k, val)| format!("{}: {}", py_repr(k), json_py_repr(val)))
                .collect();
            format!("{{{}}}", parts.join(", "))
        }
    }
}

pub fn handle_config_extract(payload: &Json) -> (bool, Json) {
    let action = match payload.get("action") {
        None | Some(Json::Null) => "extract",
        Some(Json::Str(s)) => s.as_str(),
        Some(other) => {
            return err_config_extract(format!(
                "invalid 'action' in config-extract payload: {}",
                json_py_repr(other)
            ))
        }
    };

    let Some(text) = payload.get("text").and_then(Json::as_str) else {
        return err_config_extract("missing or invalid 'text' in config-extract payload");
    };
    let filename = match payload.get("filename") {
        None | Some(Json::Null) => "",
        Some(Json::Str(s)) => s.as_str(),
        Some(other) => {
            return err_config_extract(format!(
                "filename must be a string, got {}",
                json_py_repr(other)
            ))
        }
    };

    if action == "detect" {
        return match detect_format(text, filename) {
            Ok(fmt) => (
                true,
                Json::Object(vec![
                    ("ok".to_string(), Json::Bool(true)),
                    ("format".to_string(), Json::Str(fmt)),
                ]),
            ),
            Err(e) => err_config_extract(e.0),
        };
    }

    if action != "extract" {
        return err_config_extract(format!(
            "unsupported config-extract action {}",
            py_repr(action)
        ));
    }

    let fmt = match payload.get("format") {
        None | Some(Json::Null) => "auto",
        Some(Json::Str(s)) => s.as_str(),
        Some(other) => {
            return err_config_extract(format!(
                "unsupported config format {}",
                json_py_repr(other)
            ))
        }
    };

    let max_replicas = match payload.get("max_replicas") {
        None | Some(Json::Null) => 4,
        Some(Json::Int(n)) => *n,
        Some(other) => {
            return err_config_extract(format!(
                "max_replicas must be a positive integer, got {}",
                json_py_repr(other)
            ))
        }
    };

    let emit_pools = match payload.get("emit_pools") {
        None | Some(Json::Null) => false,
        Some(Json::Bool(b)) => *b,
        Some(other) => {
            return err_config_extract(format!(
                "emit_pools must be a boolean, got {}",
                json_py_repr(other)
            ))
        }
    };

    let ignore_kinds: Vec<String> = match payload.get("ignore_kinds") {
        None | Some(Json::Null) => Vec::new(),
        Some(Json::Array(arr)) => {
            let mut v = Vec::with_capacity(arr.len());
            for item in arr {
                match item.as_str() {
                    Some(s) => v.push(s.to_string()),
                    None => {
                        return err_config_extract(format!(
                            "--ignore-kind entries must be strings, got {}",
                            json_py_repr(item)
                        ))
                    }
                }
            }
            v
        }
        Some(other) => {
            return err_config_extract(format!(
                "--ignore-kind requires a collection of kind strings, not {}",
                json_py_repr(other)
            ))
        }
    };

    match extract_config_with_warnings(
        text,
        fmt,
        filename,
        max_replicas,
        emit_pools,
        &ignore_kinds,
    ) {
        Ok((dsl, warnings)) => (
            true,
            Json::Object(vec![
                ("ok".to_string(), Json::Bool(true)),
                ("dsl".to_string(), Json::Str(dsl)),
                (
                    "warnings".to_string(),
                    Json::Array(warnings.into_iter().map(Json::Str).collect()),
                ),
            ]),
        ),
        Err(e) => err_config_extract(e.0),
    }
}

pub fn run_config_extract_cli(args: &[String]) -> ExitCode {
    let mut fmt_arg: Option<String> = None;
    let mut input_arg: Option<String> = None;
    let mut out_path: Option<PathBuf> = None;
    let mut max_replicas: i64 = 4;
    let mut emit_pools = false;
    let mut ignore_kinds: Vec<String> = Vec::new();

    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "-o" | "--output" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("[xiryu] ERROR: missing value for -o/--output");
                    return ExitCode::from(2);
                };
                out_path = Some(PathBuf::from(v));
            }
            "--max-replicas" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("[xiryu] ERROR: missing value for --max-replicas");
                    return ExitCode::from(2);
                };
                match v.parse::<i64>() {
                    Ok(n) => max_replicas = n,
                    Err(_) => {
                        eprintln!("[xiryu] ERROR: invalid --max-replicas value: {v}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--emit-pools" => {
                emit_pools = true;
            }
            "--ignore-kind" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("[xiryu] ERROR: missing value for --ignore-kind");
                    return ExitCode::from(2);
                };
                ignore_kinds.push(v.clone());
            }
            "-" => {
                if fmt_arg.is_none() {
                    fmt_arg = Some("-".to_string());
                } else if input_arg.is_none() {
                    input_arg = Some("-".to_string());
                } else {
                    eprintln!("[xiryu] ERROR: unexpected extra positional argument '-'");
                    return ExitCode::from(2);
                }
            }
            other if other.starts_with('-') => {
                eprintln!("[xiryu] ERROR: unknown argument {other}");
                return ExitCode::from(2);
            }
            other => {
                if fmt_arg.is_none() {
                    fmt_arg = Some(other.to_string());
                } else if input_arg.is_none() {
                    input_arg = Some(other.to_string());
                } else {
                    eprintln!("[xiryu] ERROR: unexpected extra positional argument {other}");
                    return ExitCode::from(2);
                }
            }
        }
        i += 1;
    }

    let Some(fmt) = fmt_arg else {
        eprintln!(
            "[xiryu] ERROR: usage: xiryu-forge config-extract <format> <input> [-o OUT] [--max-replicas N] [--emit-pools] [--ignore-kind KIND]"
        );
        return ExitCode::from(2);
    };
    let Some(input) = input_arg else {
        eprintln!(
            "[xiryu] ERROR: usage: xiryu-forge config-extract <format> <input> [-o OUT] [--max-replicas N] [--emit-pools] [--ignore-kind KIND]"
        );
        return ExitCode::from(2);
    };

    if !SUPPORTED_FORMATS.contains(&fmt.as_str()) {
        eprintln!(
            "[xiryu] ERROR: unsupported config format {} (expected one of: {})",
            py_repr(&fmt),
            SUPPORTED_FORMATS.join(", ")
        );
        return ExitCode::from(2);
    }

    if let Err(e) = validate_max_replicas(max_replicas) {
        eprintln!("[xiryu] ERROR: {}", e.0);
        return ExitCode::from(2);
    }

    if fmt != "auto" && fmt != "k8s" && !ignore_kinds.is_empty() {
        eprintln!(
            "[xiryu] ERROR: --ignore-kind is only supported for 'k8s' format, got {}",
            py_repr(&fmt)
        );
        return ExitCode::from(2);
    }

    if let Err(e) = normalize_ignore_kinds(&ignore_kinds) {
        eprintln!("[xiryu] ERROR: {}", e.0);
        return ExitCode::from(2);
    }

    let (text, filename) = if input == "-" {
        let mut buf = String::new();
        if let Err(e) = std::io::stdin().read_to_string(&mut buf) {
            eprintln!("[xiryu] ERROR: cannot read stdin: {e}");
            return ExitCode::from(2);
        }
        (buf, String::new())
    } else {
        let content = match std::fs::read_to_string(&input) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("[xiryu] ERROR: cannot read {input}: {e}");
                return ExitCode::from(2);
            }
        };
        (content, input)
    };

    let (dsl, warnings) = match extract_config_with_warnings(
        &text,
        &fmt,
        &filename,
        max_replicas,
        emit_pools,
        &ignore_kinds,
    ) {
        Ok(res) => res,
        Err(e) => {
            eprintln!("[xiryu] ERROR: {}", e.0);
            return ExitCode::from(2);
        }
    };

    for w in warnings {
        eprintln!("{w}");
    }

    if let Some(op) = out_path {
        if let Some(parent) = op.parent() {
            if !parent.as_os_str().is_empty() {
                if let Err(e) = std::fs::create_dir_all(parent) {
                    eprintln!("[xiryu] ERROR: cannot write {}: {e}", op.display());
                    return ExitCode::from(2);
                }
            }
        }
        if let Err(e) = std::fs::write(&op, dsl.as_bytes()) {
            eprintln!("[xiryu] ERROR: cannot write {}: {e}", op.display());
            return ExitCode::from(2);
        }
        println!("[domain-extract] Wrote {}", op.display());
    } else {
        print!("{dsl}");
    }
    ExitCode::SUCCESS
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reserved_words_count_matches_python() {
        assert_eq!(DSL_RESERVED_WORDS.len(), 85);
        assert!(DSL_RESERVED_WORDS.contains(&"var"));
        assert!(DSL_RESERVED_WORDS.contains(&"forbid_public_db"));
        assert!(DSL_RESERVED_WORDS.contains(&"no_single_point_of_failure"));
    }

    #[test]
    fn dsl_ident_sanitizes_reserved_and_leading_digits() {
        assert_eq!(dsl_ident("state").unwrap(), "state_id");
        assert_eq!(dsl_ident("123api").unwrap(), "n_123api");
        assert_eq!(dsl_ident("Web-API.1").unwrap(), "web_api_1");
        assert_eq!(dsl_ident("---").unwrap(), "item");
        assert!(dsl_ident("bad\nname").is_err());
    }

    // Ported from the deleted Python-internal `_dsl_ident` / `_sanitize_comment` / `_DB_PORTS` tests
    // (tests/test_config_extract.py, IdentifierSanitizerTest and TerraformExtractorTest, Issue #137 P2a).
    #[test]
    fn dsl_ident_python_cases_and_reserved_keywords() {
        assert_eq!(dsl_ident("Web-API.v2").unwrap(), "web_api_v2");
        assert_eq!(dsl_ident("123app").unwrap(), "n_123app");
        assert_eq!(dsl_ident("---").unwrap(), "item");
        assert_eq!(dsl_ident("Web-API").unwrap(), dsl_ident("Web-API").unwrap());
        for kw in [
            "and", "or", "not", "true", "false", "next", "unchanged", "state", "flags", "var", "int",
            "assume", "init", "pool", "queue", "bag", "forall", "exists", "count", "enqueue",
            "dequeue", "drop", "duplicate", "when", "set", "clear",
        ] {
            let ident = dsl_ident(kw).unwrap();
            assert_ne!(ident, kw);
            let b = ident.as_bytes();
            assert!(b[0] == b'_' || b[0].is_ascii_lowercase(), "{ident}");
            assert!(
                b.iter().all(|c| *c == b'_' || c.is_ascii_lowercase() || c.is_ascii_digit()),
                "{ident}"
            );
        }
    }

    #[test]
    fn dsl_ident_rejects_control_chars_and_sanitize_comment_flattens_them() {
        for bad in ["web\nassume false", "web\rassume false", "web\x00x", "web\t1"] {
            assert!(dsl_ident(bad).is_err(), "{bad:?}");
        }
        assert_eq!(sanitize_comment("ok\nassume false\r\t!"), "ok assume false !");
    }

    #[test]
    fn db_ports_match_the_documented_set() {
        let mut ports = DB_PORTS.to_vec();
        ports.sort_unstable();
        let mut expected = vec![5432, 3306, 1433, 1521, 27017, 6379, 9042, 9200, 11211, 5984, 26257];
        expected.sort_unstable();
        assert_eq!(ports, expected);
    }

    // Python `_cidr_list_is_public("0.0.0.0/0")` (a string, not a list) failed closed; in Rust the list
    // check sits in the callers, so the same input is checked through the Terraform extractor.
    #[test]
    fn non_list_cidr_field_fails_closed() {
        let plan = r#"{"planned_values": {"root_module": {"resources": [{
            "address": "aws_security_group.bad", "mode": "managed", "type": "aws_security_group",
            "name": "bad", "values": {"ingress": [{"from_port": 443, "to_port": 443,
            "protocol": "tcp", "cidr_blocks": "0.0.0.0/0"}]}}]}}}"#;
        let err = extract_config_with_warnings(plan, "terraform", "plan.json", 4, false, &[])
            .expect_err("a string `cidr_blocks` must fail closed");
        assert!(err.0.contains("must be a list"), "{}", err.0);
    }

    #[test]
    fn compose_extracts_public_db_and_healthcheck() {
        let yml = "\
services:
  db:
    image: postgres:16
    ports:
      - \"0.0.0.0:5432:5432\"
  web:
    image: nginx
    ports:
      - \"8080:80\"
    healthcheck:
      test: [\"CMD\", \"curl\", \"-f\", \"http://localhost\"]
    deploy:
      replicas: 2
";
        let (dsl, warnings) =
            extract_config_with_warnings(yml, "auto", "docker-compose.yml", 4, true, &[])
                .expect("compose extract should succeed");
        assert!(warnings.is_empty());
        assert!(dsl.contains("# Generated by xiryu domain extract compose <file>"));
        assert!(dsl.contains("assume has_public_port\n"));
        assert!(dsl.contains("assume svc_db_public\n"));
        assert!(dsl.contains("int cfg_db_replicas 0..4\nassume cfg_db_replicas == 1\n"));
        assert!(dsl.contains("int cfg_web_replicas 0..4\nassume cfg_web_replicas == 2\n"));
        assert!(dsl.contains("assume svc_web_healthcheck\n"));
        assert!(dsl.contains("pool services 2 {"));
    }

    #[test]
    fn k8s_ignores_safe_kind_with_warning() {
        let yml = "\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
spec:
  replicas: 2
  selector:
    matchLabels:
      app: api
  template:
    metadata:
      labels:
        app: api
    spec:
      containers:
        - name: api
          image: ghcr.io/example/api:1.0
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: cfg
data:
  key: val
";
        let (dsl, warnings) = extract_config_with_warnings(
            yml,
            "k8s",
            "manifest.yaml",
            4,
            false,
            &["ConfigMap".to_string()],
        )
        .expect("k8s extract should succeed");
        assert!(dsl.contains("int cfg_api_replicas 0..4\nassume cfg_api_replicas == 2"));
        assert_eq!(warnings.len(), 1);
        assert!(warnings[0].contains("ignored 1 Kubernetes resource(s)"));
        assert!(warnings[0].contains("ConfigMap"));
    }

    #[test]
    fn terraform_extracts_public_sg_and_unencrypted_rds() {
        let plan = r#"{
  "format_version": "1.2",
  "terraform_version": "1.6.0",
  "planned_values": {
    "root_module": {
      "resources": [
        {
          "address": "aws_security_group.db_sg",
          "type": "aws_security_group",
          "values": {
            "id": "sg-1",
            "ingress": [
              {
                "from_port": 5432,
                "to_port": 5432,
                "protocol": "tcp",
                "cidr_blocks": ["0.0.0.0/0"]
              }
            ]
          }
        },
        {
          "address": "aws_db_instance.main",
          "type": "aws_db_instance",
          "values": {
            "publicly_accessible": true,
            "storage_encrypted": false,
            "vpc_security_group_ids": ["sg-1"]
          }
        }
      ]
    }
  }
}"#;
        let (dsl, _) = extract_config_with_warnings(plan, "auto", "plan.json", 4, false, &[])
            .expect("tf extract should succeed");
        assert!(dsl.contains("assume has_public_ingress\n"));
        assert!(dsl.contains("assume public_db_exposed\n"));
        assert!(dsl.contains("assume broad_public_db_exposed\n"));
        assert!(dsl.contains("assume has_unencrypted_storage\n"));
        assert!(dsl.contains("assume publicly_accessible\n"));
    }

    #[test]
    fn handle_ipc_detect_and_rejects_bad_format() {
        let detect_payload = Json::Object(vec![
            ("action".to_string(), Json::Str("detect".to_string())),
            (
                "text".to_string(),
                Json::Str("services:\n  web:\n    image: nginx\n".to_string()),
            ),
        ]);
        let (ok, resp) = handle_config_extract(&detect_payload);
        assert!(ok);
        assert_eq!(resp.get("format").and_then(Json::as_str), Some("compose"));

        let bad_payload = Json::Object(vec![
            ("action".to_string(), Json::Str("extract".to_string())),
            ("format".to_string(), Json::Str("unknown".to_string())),
            ("text".to_string(), Json::Str("{}".to_string())),
        ]);
        let (ok, resp) = handle_config_extract(&bad_payload);
        assert!(!ok);
        assert_eq!(
            resp.get("error_kind").and_then(Json::as_str),
            Some("config_extract")
        );
    }
}
