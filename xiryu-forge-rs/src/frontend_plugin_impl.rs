//! Disposable BoDD Phase B implementation of the `xiryu-frontend/v1`
//! JSON-over-stdio external DSFL plugin protocol (Issue #426).
//!
//! Implemented strictly against the frozen contract in `frontend_plugin_spec.rs`
//! and `tests/frontend_plugin_conformance.rs`. Zero external crate dependencies.

use std::collections::HashSet;
use std::fs;

use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::schema::load_declarative_schema_from_source;
use xiryu_decl_ir::{DeclError, DeclErrorKind, DeclarativeSpec};

use crate::cnf::{DeclKind, Val};
use crate::conformance::strict_json;
use crate::frontend_plugin_spec::{
    FrontendPluginEngine, FrontendPluginError, PluginCommand, PluginLimits, PluginRole,
    PluginRunner, PluginRunnerOutput, Tier1PluginConfig, Tier1PluginResponse, Tier1PluginResult,
    Tier2LowerResponse, Tier2PluginConfig, Tier2PluginResult, Tier2SemanticsResponse,
    FRONTEND_PLUGIN_PROTOCOL, UNSANDBOXED_PLUGIN_WARNING_PREFIX,
};
use crate::json::Json;
use crate::meta_common::printable;
use crate::meta_origin_impl::DefaultMetaOriginPolicy;
use crate::meta_origin_spec::{
    MetaOriginPolicy, EXTERNAL_FRONTEND_ASSUMPTION, EXT_FRONTEND_ORIGIN,
};
use crate::solver::{SolverConfig, TempDirGuard};
use crate::trace_json::{int_str, PyVal, ESC};
use crate::tv::{validate_translation_for_with_count, BSemantics, TvScope};
use crate::verified_domain_impl::DefaultVerifiedDomainEngine;
use crate::verified_domain_spec::{
    Tier2Assurance, VerifiedDomainEngine, NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION,
    NATIVE_DOMAIN_SURFACE,
};
use crate::xry_parser::parse_xry_spec;

/// Default stateless engine implementing the `xiryu-frontend/v1` protocol contract.
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultFrontendPluginEngine;

fn sanitize_diag(s: &str, max_chars: usize) -> String {
    let prefix: String = s.chars().take(max_chars).collect();
    printable(&prefix).chars().take(max_chars).collect()
}

fn join_bounded_argv(argv: &[String], max_chars: usize) -> String {
    if max_chars == 0 || argv.is_empty() {
        return String::new();
    }
    let mut out = String::new();
    let mut count = 0usize;
    for (idx, arg) in argv.iter().enumerate() {
        if idx > 0 {
            if count >= max_chars {
                break;
            }
            out.push(' ');
            count += 1;
        }
        for ch in arg.chars() {
            if count >= max_chars {
                break;
            }
            out.push(ch);
            count += 1;
        }
        if count >= max_chars {
            break;
        }
    }
    out
}

fn validate_limits(limits: &PluginLimits) -> Result<(), FrontendPluginError> {
    let zero_field = if limits.timeout_ms == 0 {
        Some("timeout_ms")
    } else if limits.max_stdout_bytes == 0 {
        Some("max_stdout_bytes")
    } else if limits.max_stderr_bytes == 0 {
        Some("max_stderr_bytes")
    } else if limits.max_json_depth == 0 {
        Some("max_json_depth")
    } else if limits.max_json_nodes == 0 {
        Some("max_json_nodes")
    } else if limits.max_diagnostic_chars == 0 {
        Some("max_diagnostic_chars")
    } else {
        None
    };
    if let Some(field) = zero_field {
        return Err(FrontendPluginError::InvalidConfig {
            detail: format!("limit `{field}` must be greater than 0"),
        });
    }
    Ok(())
}

fn validate_command(label: &str, cmd: &PluginCommand) -> Result<(), FrontendPluginError> {
    if cmd.argv.is_empty() || cmd.argv[0].is_empty() {
        return Err(FrontendPluginError::InvalidConfig {
            detail: format!("{label} command argv must be non-empty with non-empty executable"),
        });
    }
    Ok(())
}

/// Validates Tier 1 `origin` against `^[A-Za-z0-9][A-Za-z0-9._:/-]*$` (`[Q3]`).
fn is_valid_origin(s: &str) -> bool {
    let mut bytes = s.bytes();
    let Some(first) = bytes.next() else {
        return false;
    };
    if !first.is_ascii_alphanumeric() {
        return false;
    }
    bytes.all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'/' | b'-'))
}

/// Validates Tier 2 `domain_name` against `^[a-z][a-z0-9_]*$` (`[Q3]`).
fn is_valid_domain_name(s: &str) -> bool {
    let mut bytes = s.bytes();
    let Some(first) = bytes.next() else {
        return false;
    };
    if !first.is_ascii_lowercase() {
        return false;
    }
    bytes.all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
}

fn has_origin_annotation_line(dsl_text: &str) -> bool {
    crate::annotations::find_annotation_key_in_dsl(dsl_text, EXT_FRONTEND_ORIGIN).is_some()
}

fn check_runner_output(
    role: PluginRole,
    output: &PluginRunnerOutput,
    limits: &PluginLimits,
) -> Result<(), FrontendPluginError> {
    if output.timed_out {
        return Err(FrontendPluginError::Timeout {
            role,
            timeout_ms: limits.timeout_ms,
        });
    }
    if output.stdout_truncated || output.stdout.len() > limits.max_stdout_bytes {
        return Err(FrontendPluginError::OutputLimitExceeded {
            role,
            stream: "stdout",
            limit_bytes: limits.max_stdout_bytes,
        });
    }
    if output.stderr_truncated || output.stderr.len() > limits.max_stderr_bytes {
        return Err(FrontendPluginError::OutputLimitExceeded {
            role,
            stream: "stderr",
            limit_bytes: limits.max_stderr_bytes,
        });
    }
    if output.exit_code != Some(0) {
        let lossy = String::from_utf8_lossy(&output.stderr);
        let stderr_excerpt = sanitize_diag(&lossy, limits.max_diagnostic_chars);
        return Err(FrontendPluginError::PluginExit {
            role,
            exit_code: output.exit_code,
            stderr_excerpt,
        });
    }
    Ok(())
}

fn decode_jtext(s: &str) -> String {
    if !s.contains(ESC) {
        return s.to_owned();
    }
    let mut out = String::with_capacity(s.len());
    let mut chars = s.chars();
    while let Some(ch) = chars.next() {
        if ch == ESC {
            if let Some(real) = chars.next() {
                out.push(real);
            }
        } else {
            out.push(ch);
        }
    }
    out
}

#[derive(Clone, Copy)]
enum ContainerKind {
    Object,
    Array,
}

enum ScanExpect {
    Value,
    ObjectKeyOrEnd,
    ObjectKey,
    ObjectColon,
    ArrayValueOrEnd,
    AfterValue,
}

fn skip_json_ws(bytes: &[u8], i: &mut usize) {
    while let Some(&b) = bytes.get(*i) {
        if matches!(b, b' ' | b'\t' | b'\r' | b'\n') {
            *i += 1;
        } else {
            break;
        }
    }
}

fn skip_json_string(bytes: &[u8], i: &mut usize) -> bool {
    if bytes.get(*i) != Some(&b'"') {
        return false;
    }
    *i += 1;
    while let Some(&b) = bytes.get(*i) {
        *i += 1;
        match b {
            b'"' => return true,
            b'\\' => {
                let Some(&esc) = bytes.get(*i) else {
                    return false;
                };
                *i += 1;
                match esc {
                    b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't' => {}
                    b'u' => {
                        for _ in 0..4 {
                            let Some(&h) = bytes.get(*i) else {
                                return false;
                            };
                            if !h.is_ascii_hexdigit() {
                                return false;
                            }
                            *i += 1;
                        }
                    }
                    _ => return false,
                }
            }
            0x00..=0x1F => return false,
            _ => {}
        }
    }
    false
}

fn skip_json_number(bytes: &[u8], i: &mut usize) -> bool {
    if bytes.get(*i) == Some(&b'-') {
        *i += 1;
    }
    match bytes.get(*i) {
        Some(b'0') => *i += 1,
        Some(b'1'..=b'9') => {
            *i += 1;
            while bytes.get(*i).is_some_and(u8::is_ascii_digit) {
                *i += 1;
            }
        }
        _ => return false,
    }
    if bytes.get(*i) == Some(&b'.') {
        *i += 1;
        if !bytes.get(*i).is_some_and(u8::is_ascii_digit) {
            return false;
        }
        while bytes.get(*i).is_some_and(u8::is_ascii_digit) {
            *i += 1;
        }
    }
    if matches!(bytes.get(*i), Some(b'e' | b'E')) {
        *i += 1;
        if matches!(bytes.get(*i), Some(b'+' | b'-')) {
            *i += 1;
        }
        if !bytes.get(*i).is_some_and(u8::is_ascii_digit) {
            return false;
        }
        while bytes.get(*i).is_some_and(u8::is_ascii_digit) {
            *i += 1;
        }
    }
    true
}

fn skip_json_literal(bytes: &[u8], i: &mut usize, lit: &[u8]) -> bool {
    if bytes.get(*i..).is_some_and(|rest| rest.starts_with(lit)) {
        *i += lit.len();
        true
    } else {
        false
    }
}

/// Streaming JSON budget pre-scan executed BEFORE `strict_json` materializes `PyVal`.
///
/// Tracks only a `Vec<ContainerKind>` stack bounded by `limits.max_json_depth`.
/// Counts every JSON value (object, array, string, number, bool, null) and NOT object keys,
/// matching `convert_pyval_checked`. On malformed syntax before exceeding limits, stops and
/// returns `Ok(())` so `strict_json` produces the exact existing `InvalidJson` diagnostic.
fn prescan_json_budget(
    role: PluginRole,
    text: &str,
    limits: &PluginLimits,
) -> Result<(), FrontendPluginError> {
    let bytes = text.as_bytes();
    let mut i: usize = 0;
    let mut stack: Vec<ContainerKind> = Vec::new();
    let mut expect = ScanExpect::Value;
    let mut node_count: usize = 0;

    let bump_node = |count: &mut usize| -> Result<(), FrontendPluginError> {
        *count = count.saturating_add(1);
        if *count > limits.max_json_nodes {
            return Err(FrontendPluginError::OutputLimitExceeded {
                role,
                stream: "json_nodes",
                limit_bytes: limits.max_json_nodes,
            });
        }
        Ok(())
    };

    loop {
        skip_json_ws(bytes, &mut i);
        match expect {
            ScanExpect::ObjectKeyOrEnd => match bytes.get(i) {
                Some(b'}') => {
                    i += 1;
                    if !matches!(stack.pop(), Some(ContainerKind::Object)) {
                        return Ok(());
                    }
                    expect = ScanExpect::AfterValue;
                }
                Some(b'"') => {
                    if !skip_json_string(bytes, &mut i) {
                        return Ok(());
                    }
                    expect = ScanExpect::ObjectColon;
                }
                _ => return Ok(()),
            },
            ScanExpect::ObjectKey => {
                if !skip_json_string(bytes, &mut i) {
                    return Ok(());
                }
                expect = ScanExpect::ObjectColon;
            }
            ScanExpect::ObjectColon => {
                if bytes.get(i) != Some(&b':') {
                    return Ok(());
                }
                i += 1;
                expect = ScanExpect::Value;
            }
            ScanExpect::ArrayValueOrEnd => {
                if bytes.get(i) == Some(&b']') {
                    i += 1;
                    if !matches!(stack.pop(), Some(ContainerKind::Array)) {
                        return Ok(());
                    }
                    expect = ScanExpect::AfterValue;
                } else {
                    expect = ScanExpect::Value;
                }
            }
            ScanExpect::Value => {
                let Some(&b) = bytes.get(i) else {
                    return Ok(());
                };
                match b {
                    b'{' => {
                        bump_node(&mut node_count)?;
                        if stack.len().saturating_add(1) > limits.max_json_depth {
                            return Err(FrontendPluginError::OutputLimitExceeded {
                                role,
                                stream: "json_depth",
                                limit_bytes: limits.max_json_depth,
                            });
                        }
                        i += 1;
                        stack.push(ContainerKind::Object);
                        expect = ScanExpect::ObjectKeyOrEnd;
                    }
                    b'[' => {
                        bump_node(&mut node_count)?;
                        if stack.len().saturating_add(1) > limits.max_json_depth {
                            return Err(FrontendPluginError::OutputLimitExceeded {
                                role,
                                stream: "json_depth",
                                limit_bytes: limits.max_json_depth,
                            });
                        }
                        i += 1;
                        stack.push(ContainerKind::Array);
                        expect = ScanExpect::ArrayValueOrEnd;
                    }
                    b'"' => {
                        if !skip_json_string(bytes, &mut i) {
                            return Ok(());
                        }
                        bump_node(&mut node_count)?;
                        expect = ScanExpect::AfterValue;
                    }
                    b'-' | b'0'..=b'9' => {
                        if !skip_json_number(bytes, &mut i) {
                            return Ok(());
                        }
                        bump_node(&mut node_count)?;
                        expect = ScanExpect::AfterValue;
                    }
                    b't' => {
                        if !skip_json_literal(bytes, &mut i, b"true") {
                            return Ok(());
                        }
                        bump_node(&mut node_count)?;
                        expect = ScanExpect::AfterValue;
                    }
                    b'f' => {
                        if !skip_json_literal(bytes, &mut i, b"false") {
                            return Ok(());
                        }
                        bump_node(&mut node_count)?;
                        expect = ScanExpect::AfterValue;
                    }
                    b'n' => {
                        if !skip_json_literal(bytes, &mut i, b"null") {
                            return Ok(());
                        }
                        bump_node(&mut node_count)?;
                        expect = ScanExpect::AfterValue;
                    }
                    _ => return Ok(()),
                }
            }
            ScanExpect::AfterValue => match stack.last().copied() {
                None => return Ok(()),
                Some(ContainerKind::Object) => match bytes.get(i) {
                    Some(b',') => {
                        i += 1;
                        expect = ScanExpect::ObjectKey;
                    }
                    Some(b'}') => {
                        i += 1;
                        stack.pop();
                        expect = ScanExpect::AfterValue;
                    }
                    _ => return Ok(()),
                },
                Some(ContainerKind::Array) => match bytes.get(i) {
                    Some(b',') => {
                        i += 1;
                        expect = ScanExpect::Value;
                    }
                    Some(b']') => {
                        i += 1;
                        stack.pop();
                        expect = ScanExpect::AfterValue;
                    }
                    _ => return Ok(()),
                },
            },
        }
    }
}

enum ConvertFrame<'a> {
    Enter(&'a PyVal, usize),
    BuildArray(usize),
    BuildObject(Vec<String>),
}

fn convert_pyval_checked(
    role: PluginRole,
    root: &PyVal,
    limits: &PluginLimits,
) -> Result<Json, FrontendPluginError> {
    let mut work: Vec<ConvertFrame<'_>> = vec![ConvertFrame::Enter(root, 1)];
    let mut values: Vec<Json> = Vec::new();
    let mut node_count: usize = 0;

    while let Some(frame) = work.pop() {
        match frame {
            ConvertFrame::Enter(val, depth) => {
                node_count = node_count.saturating_add(1);
                if node_count > limits.max_json_nodes {
                    return Err(FrontendPluginError::OutputLimitExceeded {
                        role,
                        stream: "json_nodes",
                        limit_bytes: limits.max_json_nodes,
                    });
                }
                match val {
                    PyVal::Null => values.push(Json::Null),
                    PyVal::Bool(b) => values.push(Json::Bool(*b)),
                    PyVal::Int(pi) => {
                        let raw = int_str(pi);
                        let n = raw.parse::<i64>().map_err(|_| {
                            FrontendPluginError::InvalidJson {
                                role,
                                detail: format!(
                                    "integer out of supported i64 range: {}",
                                    sanitize_diag(&raw, limits.max_diagnostic_chars)
                                ),
                            }
                        })?;
                        values.push(Json::Int(n));
                    }
                    PyVal::Float(raw) => {
                        let f = raw.parse::<f64>().map_err(|_| {
                            FrontendPluginError::InvalidJson {
                                role,
                                detail: format!(
                                    "invalid float literal: {}",
                                    sanitize_diag(raw, limits.max_diagnostic_chars)
                                ),
                            }
                        })?;
                        if !f.is_finite() {
                            return Err(FrontendPluginError::InvalidJson {
                                role,
                                detail: format!(
                                    "non-finite JSON number: {}",
                                    sanitize_diag(raw, limits.max_diagnostic_chars)
                                ),
                            });
                        }
                        values.push(Json::Float(f));
                    }
                    PyVal::Str(s) => values.push(Json::Str(decode_jtext(s))),
                    PyVal::List(items) => {
                        if depth > limits.max_json_depth {
                            return Err(FrontendPluginError::OutputLimitExceeded {
                                role,
                                stream: "json_depth",
                                limit_bytes: limits.max_json_depth,
                            });
                        }
                        let len = items.len();
                        if node_count.saturating_add(len) > limits.max_json_nodes {
                            return Err(FrontendPluginError::OutputLimitExceeded {
                                role,
                                stream: "json_nodes",
                                limit_bytes: limits.max_json_nodes,
                            });
                        }
                        let child_depth = depth.saturating_add(1);
                        work.push(ConvertFrame::BuildArray(len));
                        for item in items.iter().rev() {
                            work.push(ConvertFrame::Enter(item, child_depth));
                        }
                    }
                    PyVal::Dict(entries) => {
                        if depth > limits.max_json_depth {
                            return Err(FrontendPluginError::OutputLimitExceeded {
                                role,
                                stream: "json_depth",
                                limit_bytes: limits.max_json_depth,
                            });
                        }
                        if node_count.saturating_add(entries.len()) > limits.max_json_nodes {
                            return Err(FrontendPluginError::OutputLimitExceeded {
                                role,
                                stream: "json_nodes",
                                limit_bytes: limits.max_json_nodes,
                            });
                        }
                        let child_depth = depth.saturating_add(1);
                        let mut keys = Vec::with_capacity(entries.len());
                        for (k, _) in entries {
                            keys.push(decode_jtext(k));
                        }
                        work.push(ConvertFrame::BuildObject(keys));
                        for (_, v) in entries.iter().rev() {
                            work.push(ConvertFrame::Enter(v, child_depth));
                        }
                    }
                }
            }
            ConvertFrame::BuildArray(len) => {
                let split = values.len().saturating_sub(len);
                let items = values.split_off(split);
                values.push(Json::Array(items));
            }
            ConvertFrame::BuildObject(keys) => {
                let split = values.len().saturating_sub(keys.len());
                let vals = values.split_off(split);
                let entries = keys.into_iter().zip(vals).collect();
                values.push(Json::Object(entries));
            }
        }
    }

    values.pop().ok_or_else(|| FrontendPluginError::InvalidJson {
        role,
        detail: "empty JSON conversion result".to_string(),
    })
}

fn format_conf_err(err: crate::conformance::ConfErr) -> String {
    use crate::conformance::ConfErr;
    match err {
        ConfErr::Msg(m) | ConfErr::Unsupported(m) | ConfErr::Annotation(m) => m,
        ConfErr::Limit(kind, msg) => format!("{kind}: {msg}"),
        ConfErr::Cli(cli) => format!("{cli:?}"),
    }
}

fn check_envelope(
    role: PluginRole,
    doc: &Json,
    limits: &PluginLimits,
) -> Result<(), FrontendPluginError> {
    match doc.get("protocol") {
        None => {
            return Err(FrontendPluginError::ProtocolMismatch {
                role,
                expected: FRONTEND_PLUGIN_PROTOCOL,
                actual: "<missing>".to_string(),
            });
        }
        Some(Json::Str(s)) if s == FRONTEND_PLUGIN_PROTOCOL => {}
        Some(Json::Str(s)) => {
            return Err(FrontendPluginError::ProtocolMismatch {
                role,
                expected: FRONTEND_PLUGIN_PROTOCOL,
                actual: sanitize_diag(s, limits.max_diagnostic_chars),
            });
        }
        Some(other) => {
            return Err(FrontendPluginError::ProtocolMismatch {
                role,
                expected: FRONTEND_PLUGIN_PROTOCOL,
                actual: sanitize_diag(&other.to_json_string(), limits.max_diagnostic_chars),
            });
        }
    }

    let ok = doc.get("ok").and_then(Json::as_bool).ok_or_else(|| {
        FrontendPluginError::InvalidField {
            role,
            field: "ok".to_string(),
            detail: "missing or non-boolean `ok` field".to_string(),
        }
    })?;

    if !ok {
        let error_kind = match doc.get("error_kind").and_then(Json::as_str) {
            Some(k) if !k.is_empty() => sanitize_diag(k, limits.max_diagnostic_chars),
            _ => {
                return Err(FrontendPluginError::InvalidField {
                    role,
                    field: "error_kind".to_string(),
                    detail: "missing or empty string `error_kind` field".to_string(),
                });
            }
        };
        let message = match doc.get("message").and_then(Json::as_str) {
            Some(m) => sanitize_diag(m, limits.max_diagnostic_chars),
            None => {
                return Err(FrontendPluginError::InvalidField {
                    role,
                    field: "message".to_string(),
                    detail: "missing or non-string `message` field".to_string(),
                });
            }
        };
        return Err(FrontendPluginError::PluginReported {
            role,
            error_kind,
            message,
        });
    }

    Ok(())
}

fn require_non_empty_str(
    role: PluginRole,
    doc: &Json,
    field: &str,
) -> Result<String, FrontendPluginError> {
    match doc.get(field).and_then(Json::as_str) {
        Some(s) if !s.trim().is_empty() => Ok(s.to_string()),
        Some(_) => Err(FrontendPluginError::InvalidField {
            role,
            field: field.to_string(),
            detail: "must be a non-empty string".to_string(),
        }),
        None => Err(FrontendPluginError::InvalidField {
            role,
            field: field.to_string(),
            detail: "missing or non-string field".to_string(),
        }),
    }
}

fn reject_tier1_origin_field(doc: &Json, role: PluginRole) -> Result<(), FrontendPluginError> {
    if let Some(val) = doc.get("origin") {
        if !matches!(val, Json::Null) {
            return Err(FrontendPluginError::TierConflict {
                detail: format!(
                    "tier2 response ({}) must not declare non-null `origin`",
                    role.as_str()
                ),
            });
        }
    }
    Ok(())
}

fn map_decl_error(e: DeclError, max_diag_chars: usize) -> FrontendPluginError {
    let detail = sanitize_diag(&e.message, max_diag_chars);
    match e.kind {
        DeclErrorKind::Schema => FrontendPluginError::Schema { detail },
        DeclErrorKind::Limit => FrontendPluginError::Limit { detail },
        DeclErrorKind::Spec => FrontendPluginError::Spec { detail },
    }
}

fn load_schema_and_parse_dsl(
    schema_toml: &str,
    dsl_text: &str,
    source_name: &str,
    max_diag_chars: usize,
) -> Result<DeclarativeSpec, FrontendPluginError> {
    let guard = TempDirGuard::new().map_err(|e| FrontendPluginError::Io {
        detail: sanitize_diag(e.message(), max_diag_chars),
    })?;
    let schema_path = guard.path().join("schema.toml");
    fs::write(&schema_path, schema_toml.as_bytes()).map_err(|e| FrontendPluginError::Io {
        detail: sanitize_diag(&e.to_string(), max_diag_chars),
    })?;
    let schema_path_str = schema_path
        .to_str()
        .ok_or_else(|| FrontendPluginError::Io {
            detail: "non-UTF-8 temporary schema path".to_string(),
        })?;
    let schema = load_declarative_schema_from_source(schema_path_str, None, None)
        .map_err(|e| map_decl_error(e, max_diag_chars))?;
    parse_declarative_spec(
        &schema,
        dsl_text,
        &ParseOptions {
            source_name: Some(source_name),
            ..Default::default()
        },
    )
    .map_err(|e| map_decl_error(e, max_diag_chars))
}

fn upsert_object_field(ev: &mut Json, key: &str, value: Json) {
    if let Json::Object(entries) = ev {
        if let Some((_, existing)) = entries.iter_mut().find(|(k, _)| k == key) {
            *existing = value;
        } else {
            entries.push((key.to_string(), value));
        }
    }
}

#[derive(PartialEq, Eq, Hash)]
enum ValKey<'a> {
    Bool(bool),
    Enum(&'a str),
    Int(i64),
}

fn validate_unique_semantics_ids(
    role: PluginRole,
    sem: &BSemantics,
    max_diag_chars: usize,
) -> Result<(), FrontendPluginError> {
    let mut seen_vars = HashSet::with_capacity(sem.vars.len());
    for var in &sem.vars {
        if !seen_vars.insert(var.name.as_str()) {
            return Err(FrontendPluginError::InvalidSemantics {
                role,
                detail: format!(
                    "duplicate variable name {:?}",
                    sanitize_diag(&var.name, max_diag_chars)
                ),
            });
        }
        if var.kind != DeclKind::Bool {
            let mut seen_vals = HashSet::with_capacity(var.values.len());
            for val in &var.values {
                let key = match val {
                    Val::Bool(b) => ValKey::Bool(*b),
                    Val::Enum(s) => ValKey::Enum(s.as_str()),
                    Val::Int(i) => ValKey::Int(*i),
                };
                if !seen_vals.insert(key) {
                    let rendered = match val {
                        Val::Bool(b) => b.to_string(),
                        Val::Enum(s) => sanitize_diag(s, max_diag_chars),
                        Val::Int(i) => i.to_string(),
                    };
                    return Err(FrontendPluginError::InvalidSemantics {
                        role,
                        detail: format!(
                            "duplicate domain value {:?} in variable {:?}",
                            rendered,
                            sanitize_diag(&var.name, max_diag_chars)
                        ),
                    });
                }
            }
        }
    }

    let mut seen_transitions = HashSet::with_capacity(sem.transitions.len());
    for tr in &sem.transitions {
        if !seen_transitions.insert(tr.name.as_str()) {
            return Err(FrontendPluginError::InvalidSemantics {
                role,
                detail: format!(
                    "duplicate transition name {:?}",
                    sanitize_diag(&tr.name, max_diag_chars)
                ),
            });
        }
    }

    Ok(())
}

impl DefaultFrontendPluginEngine {
    pub(crate) fn compile_and_validate_tier2_with_tv_count<R: PluginRunner>(
        &self,
        runner: &mut R,
        config: &Tier2PluginConfig,
        source: &str,
        source_name: &str,
        scope: TvScope,
        cfg: &SolverConfig,
    ) -> Result<Tier2PluginResult, (FrontendPluginError, usize)> {
        if !is_valid_domain_name(&config.domain_name) {
            return Err((
                FrontendPluginError::InvalidConfig {
                    detail: format!(
                        "invalid domain_name {:?} (expected [a-z][a-z0-9_]*)",
                        printable(&config.domain_name)
                    ),
                },
                0,
            ));
        }
        validate_limits(&config.limits).map_err(|e| (e, 0))?;
        validate_command("tier2 translator", &config.translator).map_err(|e| (e, 0))?;
        validate_command("tier2 reference", &config.reference).map_err(|e| (e, 0))?;
        if config.translator.argv == config.reference.argv {
            return Err((
                FrontendPluginError::InvalidConfig {
                    detail: "tier2 translator and reference commands must be distinct executables"
                        .to_string(),
                },
                0,
            ));
        }

        let warnings = vec![
            self.unsandboxed_warning_with_limit(
                PluginRole::Tier2Translator,
                &config.translator.argv,
                config.limits.max_diagnostic_chars,
            ),
            self.unsandboxed_warning_with_limit(
                PluginRole::Tier2Reference,
                &config.reference.argv,
                config.limits.max_diagnostic_chars,
            ),
        ];

        // Path A: lower via translator executable; abort immediately on failure without invoking Path B.
        let req_a = self
            .build_request_json(PluginRole::Tier2Translator, source, source_name)
            .to_json_string();
        let out_a = runner
            .run(
                PluginRole::Tier2Translator,
                &config.translator,
                &req_a,
                &config.limits,
            )
            .map_err(|e| (e, 0))?;
        let resp_a = self
            .decode_tier2_lower_output(&out_a, &config.limits)
            .map_err(|e| (e, 0))?;
        let decl = load_schema_and_parse_dsl(
            &resp_a.schema_toml,
            &resp_a.dsl_text,
            source_name,
            config.limits.max_diagnostic_chars,
        )
        .map_err(|e| (e, 0))?;
        let xry_text = xiryu_decl_xry::emit_xry_checked(&decl).map_err(|e| {
            (
                FrontendPluginError::DomainMismatch {
                    domain: config.domain_name.clone(),
                    source_name: source_name.to_string(),
                    detail: sanitize_diag(&e.message, config.limits.max_diagnostic_chars),
                },
                0,
            )
        })?;
        let spec = parse_xry_spec(&xry_text).map_err(|e| {
            (
                FrontendPluginError::DomainMismatch {
                    domain: config.domain_name.clone(),
                    source_name: source_name.to_string(),
                    detail: sanitize_diag(&e, config.limits.max_diagnostic_chars),
                },
                0,
            )
        })?;

        // Path B: independent reference semantics executable; no fallback on failure.
        let req_b = self
            .build_request_json(PluginRole::Tier2Reference, source, source_name)
            .to_json_string();
        let out_b = runner
            .run(
                PluginRole::Tier2Reference,
                &config.reference,
                &req_b,
                &config.limits,
            )
            .map_err(|e| (e, 0))?;
        let resp_b = self
            .decode_tier2_semantics_output(&out_b, &config.limits)
            .map_err(|e| (e, 0))?;

        // Direct 1-step DRAT TV against xiryu-kernel.
        let tv_out = validate_translation_for_with_count(cfg, &resp_b.sem, &spec, scope).map_err(
            |(e, checked)| {
                (
                    FrontendPluginError::Solver {
                        domain: config.domain_name.clone(),
                        detail: sanitize_diag(e.message(), config.limits.max_diagnostic_chars),
                    },
                    checked,
                )
            },
        )?;

        let obligations_checked = tv_out.obligations_checked();
        match tv_out.status {
            "PASS" => Ok(Tier2PluginResult {
                domain_name: config.domain_name.clone(),
                source_name: source_name.to_string(),
                scope,
                schema_toml: resp_a.schema_toml,
                dsl_text: resp_a.dsl_text,
                decl,
                xry_text,
                spec,
                sem: resp_b.sem,
                tv_status: "PASS",
                tv_obligations: obligations_checked,
                tv_seconds: tv_out.seconds(),
                warnings,
            }),
            "FAIL" => Err((
                FrontendPluginError::DomainMismatch {
                    domain: config.domain_name.clone(),
                    source_name: source_name.to_string(),
                    detail: sanitize_diag(&tv_out.reason, config.limits.max_diagnostic_chars),
                },
                obligations_checked,
            )),
            "NOT_APPLICABLE" => Err((
                FrontendPluginError::TvNotApplicable {
                    domain: config.domain_name.clone(),
                    source_name: source_name.to_string(),
                    detail: sanitize_diag(&tv_out.reason, config.limits.max_diagnostic_chars),
                },
                obligations_checked,
            )),
            _ => {
                let detail = sanitize_diag(&tv_out.reason, config.limits.max_diagnostic_chars);
                if tv_out.has_rejected() {
                    Err((
                        FrontendPluginError::KernelRejected {
                            domain: config.domain_name.clone(),
                            source_name: source_name.to_string(),
                            detail,
                        },
                        obligations_checked,
                    ))
                } else {
                    Err((
                        FrontendPluginError::Solver {
                            domain: config.domain_name.clone(),
                            detail,
                        },
                        obligations_checked,
                    ))
                }
            }
        }
    }
}

impl FrontendPluginEngine for DefaultFrontendPluginEngine {
    fn unsandboxed_warning_with_limit(
        &self,
        role: PluginRole,
        argv: &[String],
        max_diagnostic_chars: usize,
    ) -> String {
        let joined = join_bounded_argv(argv, max_diagnostic_chars);
        let sanitized_cmd = sanitize_diag(&joined, max_diagnostic_chars);
        format!(
            "{UNSANDBOXED_PLUGIN_WARNING_PREFIX} ({}): {sanitized_cmd} (xiryu provides no OS sandbox or Wasm runtime; isolate untrusted plugins externally)",
            role.as_str()
        )
    }

    fn build_request_json(&self, role: PluginRole, source: &str, source_name: &str) -> Json {
        Json::Object(vec![
            (
                "protocol".to_string(),
                Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
            ),
            ("mode".to_string(), Json::Str(role.mode_str().to_string())),
            ("op".to_string(), Json::Str(role.op_str().to_string())),
            ("source".to_string(), Json::Str(source.to_string())),
            (
                "source_name".to_string(),
                Json::Str(source_name.to_string()),
            ),
        ])
    }

    fn parse_response_json(
        &self,
        role: PluginRole,
        stdout: &[u8],
        limits: &PluginLimits,
    ) -> Result<Json, FrontendPluginError> {
        if stdout.len() > limits.max_stdout_bytes {
            return Err(FrontendPluginError::OutputLimitExceeded {
                role,
                stream: "stdout",
                limit_bytes: limits.max_stdout_bytes,
            });
        }
        let text = std::str::from_utf8(stdout).map_err(|e| FrontendPluginError::InvalidJson {
            role,
            detail: sanitize_diag(&format!("invalid UTF-8: {e}"), limits.max_diagnostic_chars),
        })?;
        prescan_json_budget(role, text, limits)?;
        let py = strict_json(text, "plugin response").map_err(|e| {
            FrontendPluginError::InvalidJson {
                role,
                detail: sanitize_diag(&format_conf_err(e), limits.max_diagnostic_chars),
            }
        })?;
        if !matches!(py, PyVal::Dict(_)) {
            return Err(FrontendPluginError::InvalidJson {
                role,
                detail: "response root must be a JSON object".to_string(),
            });
        }
        convert_pyval_checked(role, &py, limits)
    }

    fn decode_tier1_output(
        &self,
        output: &PluginRunnerOutput,
        limits: &PluginLimits,
    ) -> Result<Tier1PluginResponse, FrontendPluginError> {
        let role = PluginRole::Tier1;
        check_runner_output(role, output, limits)?;
        let doc = self.parse_response_json(role, &output.stdout, limits)?;
        check_envelope(role, &doc, limits)?;

        let schema_toml = require_non_empty_str(role, &doc, "schema_toml")?;
        let dsl_text = require_non_empty_str(role, &doc, "dsl_text")?;
        let origin = match doc.get("origin").and_then(Json::as_str) {
            Some(o) if is_valid_origin(o) => o.to_string(),
            Some(o) => {
                return Err(FrontendPluginError::InvalidField {
                    role,
                    field: "origin".to_string(),
                    detail: format!(
                        "invalid origin identifier {:?} (expected [A-Za-z0-9][A-Za-z0-9._:/-]*)",
                        sanitize_diag(o, limits.max_diagnostic_chars)
                    ),
                });
            }
            None => {
                return Err(FrontendPluginError::InvalidField {
                    role,
                    field: "origin".to_string(),
                    detail: "missing or non-string `origin` field".to_string(),
                });
            }
        };

        Ok(Tier1PluginResponse {
            schema_toml,
            dsl_text,
            origin,
        })
    }

    fn decode_tier2_lower_output(
        &self,
        output: &PluginRunnerOutput,
        limits: &PluginLimits,
    ) -> Result<Tier2LowerResponse, FrontendPluginError> {
        let role = PluginRole::Tier2Translator;
        check_runner_output(role, output, limits)?;
        let doc = self.parse_response_json(role, &output.stdout, limits)?;
        check_envelope(role, &doc, limits)?;
        reject_tier1_origin_field(&doc, role)?;

        let schema_toml = require_non_empty_str(role, &doc, "schema_toml")?;
        let dsl_text = require_non_empty_str(role, &doc, "dsl_text")?;
        if has_origin_annotation_line(&dsl_text) {
            return Err(FrontendPluginError::TierConflict {
                detail: format!(
                    "tier2 DSL output ({}) must not contain `#: {EXT_FRONTEND_ORIGIN}:`",
                    role.as_str()
                ),
            });
        }

        Ok(Tier2LowerResponse {
            schema_toml,
            dsl_text,
        })
    }

    fn decode_tier2_semantics_output(
        &self,
        output: &PluginRunnerOutput,
        limits: &PluginLimits,
    ) -> Result<Tier2SemanticsResponse, FrontendPluginError> {
        let role = PluginRole::Tier2Reference;
        check_runner_output(role, output, limits)?;
        let doc = self.parse_response_json(role, &output.stdout, limits)?;
        check_envelope(role, &doc, limits)?;
        reject_tier1_origin_field(&doc, role)?;

        let sem_json = match doc.get("semantics") {
            Some(obj @ Json::Object(_)) => obj,
            _ => {
                return Err(FrontendPluginError::InvalidSemantics {
                    role,
                    detail: "missing or non-object `semantics` field".to_string(),
                });
            }
        };
        let sem = BSemantics::from_json_at(sem_json, 1).map_err(|e| {
            FrontendPluginError::InvalidSemantics {
                role,
                detail: sanitize_diag(&e, limits.max_diagnostic_chars),
            }
        })?;
        validate_unique_semantics_ids(role, &sem, limits.max_diagnostic_chars)?;

        Ok(Tier2SemanticsResponse { sem })
    }

    fn compile_tier1<R: PluginRunner>(
        &self,
        runner: &mut R,
        config: &Tier1PluginConfig,
        source: &str,
        source_name: &str,
    ) -> Result<Tier1PluginResult, FrontendPluginError> {
        validate_limits(&config.limits)?;
        validate_command("tier1", &config.command)?;

        let warnings = vec![self.unsandboxed_warning_with_limit(
            PluginRole::Tier1,
            &config.command.argv,
            config.limits.max_diagnostic_chars,
        )];
        let req_json = self
            .build_request_json(PluginRole::Tier1, source, source_name)
            .to_json_string();
        let output = runner.run(PluginRole::Tier1, &config.command, &req_json, &config.limits)?;
        let resp = self.decode_tier1_output(&output, &config.limits)?;

        let _ = load_schema_and_parse_dsl(
            &resp.schema_toml,
            &resp.dsl_text,
            source_name,
            config.limits.max_diagnostic_chars,
        )?;

        let origins = std::slice::from_ref(&resp.origin);
        let assurance_note = DefaultMetaOriginPolicy.apply_origin_to_assurance("", origins);
        let unmodeled_note = DefaultMetaOriginPolicy.apply_origin_to_unmodeled("", origins);

        Ok(Tier1PluginResult {
            origin: resp.origin,
            source_name: source_name.to_string(),
            schema_toml: resp.schema_toml,
            dsl_text: resp.dsl_text,
            warnings,
            assurance_note,
            unmodeled_note,
        })
    }

    fn compile_and_validate_tier2<R: PluginRunner>(
        &self,
        runner: &mut R,
        config: &Tier2PluginConfig,
        source: &str,
        source_name: &str,
        scope: TvScope,
        cfg: &SolverConfig,
    ) -> Result<Tier2PluginResult, FrontendPluginError> {
        self.compile_and_validate_tier2_with_tv_count(
            runner,
            config,
            source,
            source_name,
            scope,
            cfg,
        )
        .map_err(|(e, _)| e)
    }

    fn attach_tier1_evidence(
        &self,
        ev: &mut Json,
        origin: &str,
    ) -> Result<(), FrontendPluginError> {
        if !is_valid_origin(origin) {
            return Err(FrontendPluginError::InvalidField {
                role: PluginRole::Tier1,
                field: "origin".to_string(),
                detail: format!(
                    "invalid origin identifier {:?} (expected [A-Za-z0-9][A-Za-z0-9._:/-]*)",
                    printable(origin)
                ),
            });
        }
        if !matches!(ev, Json::Object(_)) {
            return Ok(());
        }

        let has_t2_surface = ev.get("surface").and_then(Json::as_str) == Some(NATIVE_DOMAIN_SURFACE);
        let has_t2_domain = ev
            .get("native_domain")
            .and_then(|v| v.get("present"))
            .and_then(Json::as_bool)
            == Some(true);
        let has_t2_assumption = ev
            .get("assumptions")
            .and_then(Json::as_array)
            .is_some_and(|arr| {
                arr.iter()
                    .any(|x| x.as_str() == Some(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION))
            });
        if has_t2_surface || has_t2_domain || has_t2_assumption {
            return Err(FrontendPluginError::TierConflict {
                detail: "cannot attach Tier 1 external_frontend evidence to Tier 2 native_verified_domain evidence".to_string(),
            });
        }

        let mut merged = vec![origin.to_string()];
        if let Some(arr) = ev
            .get("external_frontend")
            .and_then(|v| v.get("origins"))
            .and_then(Json::as_array)
        {
            for item in arr {
                if let Some(s) = item.as_str() {
                    if !s.is_empty() {
                        merged.push(s.to_string());
                    }
                }
            }
        }
        if let Some(arr) = ev.get("frontend_origins").and_then(Json::as_array) {
            for item in arr {
                if let Some(s) = item.as_str() {
                    if !s.is_empty() {
                        merged.push(s.to_string());
                    }
                }
            }
        }
        merged.sort();
        merged.dedup();

        DefaultMetaOriginPolicy.attach_origin_evidence(ev, &merged);
        upsert_object_field(
            ev,
            "frontend_origins",
            Json::Array(merged.into_iter().map(Json::Str).collect()),
        );
        upsert_object_field(
            ev,
            "frontend_plugin",
            Json::Object(vec![
                (
                    "protocol".to_string(),
                    Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
                ),
                ("mode".to_string(), Json::Str("tier1".to_string())),
                ("origin".to_string(), Json::Str(origin.to_string())),
                ("sandboxed".to_string(), Json::Bool(false)),
            ]),
        );
        Ok(())
    }

    fn attach_tier2_evidence(
        &self,
        ev: &mut Json,
        domain_name: &str,
        level: Tier2Assurance,
        tv_obligations: usize,
    ) -> Result<(), FrontendPluginError> {
        if !is_valid_domain_name(domain_name) {
            return Err(FrontendPluginError::InvalidConfig {
                detail: format!(
                    "invalid domain_name {:?} (expected [a-z][a-z0-9_]*)",
                    printable(domain_name)
                ),
            });
        }
        if !matches!(ev, Json::Object(_)) {
            return Ok(());
        }

        let has_t1_ext = ev
            .get("external_frontend")
            .and_then(|v| v.get("present"))
            .and_then(Json::as_bool)
            == Some(true);
        let has_t1_assumption = ev
            .get("assumptions")
            .and_then(Json::as_array)
            .is_some_and(|arr| {
                arr.iter()
                    .any(|x| x.as_str() == Some(EXTERNAL_FRONTEND_ASSUMPTION))
            });
        if has_t1_ext || has_t1_assumption {
            return Err(FrontendPluginError::TierConflict {
                detail: "cannot attach Tier 2 native_verified_domain evidence to Tier 1 external_frontend evidence".to_string(),
            });
        }

        DefaultVerifiedDomainEngine.attach_tier2_evidence(ev, domain_name, level, tv_obligations);
        upsert_object_field(
            ev,
            "frontend_plugin",
            Json::Object(vec![
                (
                    "protocol".to_string(),
                    Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
                ),
                ("mode".to_string(), Json::Str("tier2".to_string())),
                ("domain".to_string(), Json::Str(domain_name.to_string())),
                ("sandboxed".to_string(), Json::Bool(false)),
                ("distinct_commands".to_string(), Json::Bool(true)),
            ]),
        );
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::{Path, PathBuf};

    struct StaticTier2Runner {
        lower_stdout: Vec<u8>,
        ref_stdout: Vec<u8>,
    }

    impl PluginRunner for StaticTier2Runner {
        fn run(
            &mut self,
            role: PluginRole,
            _command: &PluginCommand,
            _request_json: &str,
            _limits: &PluginLimits,
        ) -> Result<PluginRunnerOutput, FrontendPluginError> {
            let stdout = match role {
                PluginRole::Tier2Translator => self.lower_stdout.clone(),
                PluginRole::Tier2Reference => self.ref_stdout.clone(),
                PluginRole::Tier1 => panic!("unexpected Tier1 role"),
            };
            Ok(PluginRunnerOutput {
                exit_code: Some(0),
                stdout,
                stderr: Vec::new(),
                timed_out: false,
                stdout_truncated: false,
                stderr_truncated: false,
                reaped: true,
            })
        }
    }

    fn test_tool(env_key: &str, fallbacks: &[&str]) -> PathBuf {
        if let Some(p) = std::env::var_os(env_key)
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .filter(|p| p.is_file())
        {
            return p;
        }
        for f in fallbacks {
            let p = PathBuf::from(f);
            if p.is_file() {
                return p;
            }
        }
        panic!("missing required tool for {env_key}");
    }

    #[cfg(unix)]
    #[test]
    fn tv_solver_error_on_second_obligation_preserves_partial_count() {
        use std::os::unix::fs::PermissionsExt;

        let real_cadical = crate::cli::tools::find_cadical()
            .expect("cadical binary required for frontend plugin TV unit test");
        let kernel_fallback = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .join("xiryu-kernel/target/release/xiryu-kernel");
        let kernel = test_tool("XIRYU_KERNEL", &[kernel_fallback.to_str().unwrap()]);

        let guard = TempDirGuard::new().expect("temp dir");
        let count_path = guard.path().join("call_count");
        let wrapper_path = guard.path().join("cadical_fail_second.sh");
        let sh_quote = |p: &Path| p.to_string_lossy().replace('\'', "'\\''");
        let script = format!(
            "#!/bin/sh\n\
             count_file='{}'\n\
             n=0\n\
             if [ -f \"$count_file\" ]; then\n\
                 n=$(cat \"$count_file\")\n\
             fi\n\
             n=$((n + 1))\n\
             printf '%s' \"$n\" > \"$count_file\"\n\
             if [ \"$n\" -eq 1 ]; then\n\
                 exec '{}' \"$@\"\n\
             fi\n\
             echo 'simulated cadical failure on obligation 2' >&2\n\
             exit 1\n",
            sh_quote(&count_path),
            sh_quote(&real_cadical),
        );
        fs::write(&wrapper_path, script.as_bytes()).expect("write wrapper");
        let mut perms = fs::metadata(&wrapper_path).expect("metadata").permissions();
        perms.set_mode(0o755);
        fs::set_permissions(&wrapper_path, perms).expect("chmod wrapper");

        let schema_toml = r#"
[domain]
name = "partial_tv_test"
description = "Minimal state machine for TV solver error obligation count test"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[limits]
max_steps = 4
max_states = 4
max_enums = 4
max_enum_values = 4
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 4

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"#;
        let dsl_text = "\
mode bmc
steps 1
states s0, s1
initial s0
flags ok
transition go: s0 -> s1 set ok
invariant state != s1 or ok
";
        let lower_json = Json::Object(vec![
            (
                "protocol".to_string(),
                Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
            ),
            ("ok".to_string(), Json::Bool(true)),
            ("schema_toml".to_string(), Json::Str(schema_toml.to_string())),
            ("dsl_text".to_string(), Json::Str(dsl_text.to_string())),
        ])
        .to_json_string();
        let ref_json = r#"{
            "protocol": "xiryu-frontend/v1",
            "ok": true,
            "semantics": {
                "mode": "bmc",
                "horizon": 1,
                "vars": [
                    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
                    {"name": "flg_ok", "kind": "bool"}
                ],
                "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", false]]],
                "assume": ["const", true],
                "bad": ["and", [["cur", "wf_state", "st_s1"], ["cur", "flg_ok", false]]],
                "transitions": [
                    {
                        "name": "act_go",
                        "label": "go",
                        "rel": ["and", [["cur", "wf_state", "st_s0"], ["next", "wf_state", "st_s1"], ["next", "flg_ok", true]]]
                    }
                ],
                "eventuallies": [],
                "always_eventuallies": [],
                "justices": [],
                "compassions": []
            }
        }"#;
        let mut runner = StaticTier2Runner {
            lower_stdout: lower_json.into_bytes(),
            ref_stdout: ref_json.as_bytes().to_vec(),
        };
        let config = Tier2PluginConfig {
            domain_name: "partial_tv_plugin".to_string(),
            translator: PluginCommand {
                argv: vec!["/bin/true".to_string()],
            },
            reference: PluginCommand {
                argv: vec!["/bin/echo".to_string()],
            },
            limits: PluginLimits::default(),
        };
        let cfg = SolverConfig {
            cadical: wrapper_path,
            kernel,
            threads: 1,
            skip_protocol_check: true,
            cancel: None,
            parent_cancel: None,
        };

        let err = DefaultFrontendPluginEngine
            .compile_and_validate_tier2_with_tv_count(
                &mut runner,
                &config,
                "placeholder\n",
                "partial.t2",
                TvScope::DeclaredHorizon,
                &cfg,
            )
            .expect_err("second obligation solver failure must return Err");
        assert!(
            matches!(&err, (FrontendPluginError::Solver { .. }, 1)),
            "expected Err((FrontendPluginError::Solver {{ .. }}, 1)), got: {err:?}"
        );
        let calls = fs::read_to_string(&count_path).expect("read call_count");
        assert_eq!(calls.trim(), "2", "wrapper should have been called exactly twice");
    }
}
