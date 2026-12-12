//! Fail-closed SQL migration extractor lowering PostgreSQL & MySQL DDL/DML to `.sqlm`.
//! Mirrors `xiryu-forge/sql_extract.py` 1-to-1 with zero external dependencies.

pub mod extractor;
pub mod lexer;
pub mod manifest;

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt;
use std::io::Read as _;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use crate::json::Json;

pub const SUPPORTED_DIALECTS: [&str; 2] = ["postgres", "mysql"];

pub const SUPPORTED_POLICIES: [&str; 5] = [
    "read_write_safety",
    "backfill_safety",
    "zero_downtime_lock",
    "fk_integrity",
    "soft_delete_integrity",
];

pub const MAX_HORIZON: i64 = 32;
pub const MAX_TABLES: usize = 4;
pub const MAX_COLS_PER_TABLE: usize = 6;
pub const MAX_TOTAL_COLS: usize = 12;
pub const MAX_RELEASES: usize = 4;
pub const MAX_RAW_MIG_STMTS: usize = 12;
pub const MAX_TOTAL_FKS: usize = 6;

const SQLM_RESERVED_IDENTS: [&str; 20] = [
    "pk",
    "not_null",
    "nullable",
    "default",
    "unique",
    "soft_delete",
    "on_delete",
    "cascade",
    "restrict",
    "set_null",
    "not_valid",
    "lock_none",
    "concurrently",
    "allow_rollback",
    "and",
    "or",
    "not",
    "true",
    "false",
    "none",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SqlExtractError(pub String);

impl SqlExtractError {
    pub fn new(msg: impl Into<String>) -> Self {
        Self(msg.into())
    }
}

impl fmt::Display for SqlExtractError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

#[derive(Debug, Clone)]
pub struct SqlInputUnit {
    pub label: String,
    pub match_names: Vec<String>,
    pub content: String,
}

#[derive(Debug, Clone)]
pub struct ColDef {
    pub name: String,
    pub pk: bool,
    pub not_null: bool,
    pub has_default: bool,
    pub unique: bool,
    pub soft_delete: bool,
    pub sql_type: Option<String>,
}

#[derive(Debug, Clone)]
pub struct FkDef {
    pub col: String,
    pub parent_table: String,
    pub parent_col: String,
    pub on_delete: Option<String>,
}

#[derive(Debug, Clone)]
pub struct ConstraintInfo {
    #[allow(dead_code)]
    pub name: String,
    pub kind: String,
    pub col: String,
    pub valid: bool,
}

#[derive(Debug, Clone)]
pub struct TableState {
    pub name: String,
    pub baseline_cols: Vec<ColDef>,
    pub baseline_fks: Vec<FkDef>,
    pub live_cols: HashMap<String, ColDef>,
    pub live_fks: HashMap<String, FkDef>,
    pub live_constraints: BTreeMap<String, ConstraintInfo>,
    pub known_col_names: HashMap<String, String>,
}

impl TableState {
    pub fn new(name: String) -> Self {
        Self {
            name,
            baseline_cols: Vec::new(),
            baseline_fks: Vec::new(),
            live_cols: HashMap::new(),
            live_fks: HashMap::new(),
            live_constraints: BTreeMap::new(),
            known_col_names: HashMap::new(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct ReleaseDef {
    pub name: String,
    pub reads: Vec<(String, String)>,
    pub writes: Vec<(String, String)>,
    pub soft_deletes: Vec<String>,
    pub hard_deletes: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct DeployAfterRule {
    pub after_file: Option<String>,
    pub after_step: Option<usize>,
    pub from_rel: String,
    pub to_rel: String,
    pub kind: String,
    pub pods: Option<i64>,
    pub min_ready: Option<i64>,
}

#[derive(Debug, Clone)]
pub struct ManifestData {
    pub source_name: String,
    pub dialect: Option<String>,
    pub horizon: Option<i64>,
    pub allow_rollback: Option<bool>,
    pub initial_release: Option<String>,
    pub checks: Option<Vec<String>>,
    pub tables: Vec<(TableState, Vec<(String, String, Option<String>, Option<String>)>)>,
    pub releases: Vec<ReleaseDef>,
    pub deploy_after: Vec<DeployAfterRule>,
}

impl ManifestData {
    pub fn new(source_name: String) -> Self {
        Self {
            source_name,
            dialect: None,
            horizon: None,
            allow_rollback: None,
            initial_release: None,
            checks: None,
            tables: Vec::new(),
            releases: Vec::new(),
            deploy_after: Vec::new(),
        }
    }
}

pub fn py_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            c if c == quote => {
                out.push('\\');
                out.push(quote);
            }
            c if c.is_control() => {
                let cp = c as u32;
                if cp <= 0xff {
                    out.push_str(&format!("\\x{cp:02x}"));
                } else {
                    out.push_str(&format!("\\u{cp:04x}"));
                }
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

pub fn one_line_text(text: &str, max_len: usize) -> String {
    let mut collapsed = String::with_capacity(text.len());
    let mut in_ws = false;
    for ch in text.chars() {
        if ch.is_whitespace() {
            if !collapsed.is_empty() && !in_ws {
                collapsed.push(' ');
            }
            in_ws = true;
        } else {
            in_ws = false;
            collapsed.push(ch);
        }
    }
    if collapsed.ends_with(' ') {
        collapsed.pop();
    }
    if collapsed.chars().count() > max_len {
        let mut out: String = collapsed.chars().take(max_len.saturating_sub(3)).collect();
        out.push_str("...");
        out
    } else {
        collapsed
    }
}

pub fn sql_err(filename: &str, line: Option<usize>, msg: &str, snippet: Option<&str>) -> SqlExtractError {
    let clean_msg = one_line_text(msg, 240);
    let loc = match line {
        Some(ln) => format!("{filename}:{ln}"),
        None => filename.to_string(),
    };
    if let Some(snip) = snippet {
        if !snip.is_empty() {
            let clean_snip = one_line_text(snip, 96);
            return SqlExtractError::new(format!("{loc}: {clean_msg} (near: {clean_snip})"));
        }
    }
    SqlExtractError::new(format!("{loc}: {clean_msg}"))
}

pub fn is_sqlm_ident(raw: &str) -> bool {
    let mut chars = raw.chars();
    match chars.next() {
        Some(c) if c.is_ascii_alphabetic() || c == '_' => {}
        _ => return false,
    }
    chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

pub fn is_sqlm_reserved_ident(raw: &str) -> bool {
    let lower = raw.to_ascii_lowercase();
    SQLM_RESERVED_IDENTS.iter().any(|k| *k == lower)
}

pub fn validate_sqlm_ident(
    raw: &str,
    kind: &str,
    filename: &str,
    line: Option<usize>,
    snippet: Option<&str>,
) -> Result<String, SqlExtractError> {
    if !is_sqlm_ident(raw) {
        return Err(sql_err(
            filename,
            line,
            &format!(
                "invalid {kind} identifier {}; must match [A-Za-z_][A-Za-z0-9_]*",
                py_repr(raw)
            ),
            snippet,
        ));
    }
    if is_sqlm_reserved_ident(raw) {
        return Err(sql_err(
            filename,
            line,
            &format!(
                "{kind} identifier {} collides with reserved .sqlm keyword",
                py_repr(raw)
            ),
            snippet,
        ));
    }
    Ok(raw.to_string())
}

pub fn is_nonneg_canonical_int_str(s: &str) -> bool {
    if s == "0" {
        return true;
    }
    let mut b = s.bytes();
    matches!(b.next(), Some(b'1'..=b'9')) && b.all(|c| c.is_ascii_digit())
}

pub fn parse_rolling_deploy_opts_str(
    opts_raw: Option<&str>,
    dep_kind: &str,
    filename: &str,
    line: Option<usize>,
    snippet: Option<&str>,
) -> Result<String, SqlExtractError> {
    let Some(opts_raw) = opts_raw else {
        return Ok(String::new());
    };
    if opts_raw.is_empty() {
        return Ok(String::new());
    }
    if dep_kind != "rolling_deploy" {
        return Err(sql_err(
            filename,
            line,
            &format!(
                "`{dep_kind}` does not accept deploy parameters {} (only `rolling_deploy` accepts `(pods: N, min_ready: M)`)",
                py_repr(opts_raw)
            ),
            snippet,
        ));
    }
    let inner = opts_raw.trim();
    if !(inner.starts_with('(') && inner.ends_with(')')) {
        return Err(sql_err(
            filename,
            line,
            &format!("invalid rolling_deploy options {}", py_repr(opts_raw)),
            snippet,
        ));
    }
    let body = inner[1..inner.len() - 1].trim();
    if body.is_empty() {
        return Ok(String::new());
    }
    let mut seen: HashMap<String, i64> = HashMap::new();
    let mut ordered_parts: Vec<String> = Vec::new();
    for part in body.split(',') {
        let p = part.trim();
        if p.is_empty() {
            continue;
        }
        let Some((k_part, v_part)) = p.split_once(':') else {
            return Err(sql_err(
                filename,
                line,
                &format!(
                    "expected `<opt>: <int>` in rolling_deploy options, got {}",
                    py_repr(p)
                ),
                snippet,
            ));
        };
        let k_raw = k_part.trim();
        let v_raw = v_part.trim();
        if k_raw != "pods" && k_raw != "min_ready" {
            return Err(sql_err(
                filename,
                line,
                &format!(
                    "unknown rolling_deploy parameter {} (expected 'pods' or 'min_ready')",
                    py_repr(k_raw)
                ),
                snippet,
            ));
        }
        if seen.contains_key(k_raw) {
            return Err(sql_err(
                filename,
                line,
                &format!("duplicate rolling_deploy parameter {}", py_repr(k_raw)),
                snippet,
            ));
        }
        if !is_nonneg_canonical_int_str(v_raw) {
            return Err(sql_err(
                filename,
                line,
                &format!(
                    "invalid integer literal {} for rolling_deploy `{k_raw}`",
                    py_repr(v_raw)
                ),
                snippet,
            ));
        }
        let val: i64 = v_raw.parse().map_err(|_| {
            sql_err(
                filename,
                line,
                &format!(
                    "invalid integer literal {} for rolling_deploy `{k_raw}`",
                    py_repr(v_raw)
                ),
                snippet,
            )
        })?;
        if k_raw == "pods" && val < 1 {
            return Err(sql_err(
                filename,
                line,
                "`pods` must be >= 1 in rolling_deploy",
                snippet,
            ));
        }
        seen.insert(k_raw.to_string(), val);
        ordered_parts.push(format!("{k_raw}: {val}"));
    }
    if let (Some(&pods), Some(&min_ready)) = (seen.get("pods"), seen.get("min_ready")) {
        if min_ready > pods {
            return Err(sql_err(
                filename,
                line,
                "`min_ready` cannot exceed `pods` in rolling_deploy",
                snippet,
            ));
        }
    }
    if ordered_parts.is_empty() {
        Ok(String::new())
    } else {
        Ok(format!(" ({})", ordered_parts.join(", ")))
    }
}

pub fn match_deploy_pragma(s: &str) -> Option<(&'static str, String, String, Option<String>)> {
    let prefixes: [(&str, &'static str); 3] = [
        ("rolling_deploy", "rolling_deploy"),
        ("start_deploy", "start_deploy"),
        ("complete_deploy", "complete_deploy"),
    ];
    let mut found: Option<(&'static str, &str)> = None;
    for (p, kind) in prefixes {
        if let Some(after) = s.strip_prefix(p) {
            if let Some(first) = after.chars().next() {
                if first.is_whitespace() {
                    found = Some((kind, after));
                    break;
                }
            }
        }
    }
    let (dep_kind, rest) = found?;
    let rest = rest.trim_start();
    let r1_len = rest
        .char_indices()
        .take_while(|&(idx, c)| {
            if idx == 0 {
                c.is_ascii_alphabetic() || c == '_'
            } else {
                c.is_ascii_alphanumeric() || c == '_'
            }
        })
        .map(|(_, c)| c.len_utf8())
        .sum::<usize>();
    if r1_len == 0 {
        return None;
    }
    let r1 = &rest[..r1_len];
    let after_r1 = rest[r1_len..].trim_start();
    let after_arrow = after_r1.strip_prefix("->")?.trim_start();
    let r2_len = after_arrow
        .char_indices()
        .take_while(|&(idx, c)| {
            if idx == 0 {
                c.is_ascii_alphabetic() || c == '_'
            } else {
                c.is_ascii_alphanumeric() || c == '_'
            }
        })
        .map(|(_, c)| c.len_utf8())
        .sum::<usize>();
    if r2_len == 0 {
        return None;
    }
    let r2 = &after_arrow[..r2_len];
    let tail = after_arrow[r2_len..].trim_start();
    if tail.is_empty() {
        return Some((dep_kind, r1.to_string(), r2.to_string(), None));
    }
    if tail.starts_with('(') && tail.ends_with(')') {
        return Some((dep_kind, r1.to_string(), r2.to_string(), Some(tail.to_string())));
    }
    None
}

pub fn normalize_on_delete(
    mode_raw: &str,
    filename: &str,
    line: Option<usize>,
    snippet: Option<&str>,
) -> Result<String, SqlExtractError> {
    let m = mode_raw.trim().to_ascii_lowercase().replace(' ', "_");
    match m.as_str() {
        "cascade" => Ok("cascade".to_string()),
        "restrict" | "no_action" => Ok("restrict".to_string()),
        "set_null" => Ok("set_null".to_string()),
        _ => Err(sql_err(
            filename,
            line,
            &format!(
                "unsupported ON DELETE action {} (expected CASCADE, RESTRICT, NO ACTION, or SET NULL)",
                py_repr(mode_raw)
            ),
            snippet,
        )),
    }
}

pub fn normalize_checks(checks_items: &[String], source: &str) -> Result<Vec<String>, SqlExtractError> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for entry in checks_items {
        for part in entry.split(',') {
            let p = part.trim();
            if p.is_empty() {
                continue;
            }
            if !SUPPORTED_POLICIES.contains(&p) {
                return Err(SqlExtractError::new(format!(
                    "{source}: unknown check policy {}; supported policies: {}",
                    py_repr(p),
                    SUPPORTED_POLICIES.join(", ")
                )));
            }
            if seen.insert(p.to_string()) {
                out.push(p.to_string());
            }
        }
    }
    if out.is_empty() {
        return Err(SqlExtractError::new(format!("{source}: checks list cannot be empty")));
    }
    Ok(out)
}

fn read_sql_file_raw(path: &Path) -> Result<String, SqlExtractError> {
    let bytes = std::fs::read(path)
        .map_err(|e| SqlExtractError::new(format!("cannot read SQL file {}: {e}", path.display())))?;
    String::from_utf8(bytes)
        .map_err(|e| SqlExtractError::new(format!("cannot read SQL file {}: invalid UTF-8 ({e})", path.display())))
}

#[derive(Debug, Clone, Copy)]
pub enum StdinSource<'a> {
    Provided(&'a str),
    ReadOsStdin,
    Forbidden,
}

fn normalize_input_path(raw: &str) -> PathBuf {
    let mut out = PathBuf::new();
    for comp in Path::new(raw).components() {
        if !matches!(comp, std::path::Component::CurDir) {
            out.push(comp);
        }
    }
    if out.as_os_str().is_empty() {
        PathBuf::from(".")
    } else {
        out
    }
}

fn resolve_fs_path(cwd: Option<&Path>, p: &Path) -> PathBuf {
    match cwd {
        Some(base) if p.is_relative() => base.join(p),
        _ => p.to_path_buf(),
    }
}

pub fn collect_sql_inputs(
    inputs: &[String],
    stdin_src: StdinSource<'_>,
    cwd: Option<&Path>,
) -> Result<Vec<SqlInputUnit>, SqlExtractError> {
    if inputs.is_empty() {
        return Err(SqlExtractError::new("no SQL input files or directories provided"));
    }
    let mut units = Vec::new();
    let mut seen_stdin = false;

    for (idx, entry_str) in inputs.iter().enumerate() {
        if entry_str == "-" {
            if seen_stdin {
                return Err(SqlExtractError::new("stdin ('-') cannot be specified more than once"));
            }
            seen_stdin = true;
            let content = match stdin_src {
                StdinSource::Provided(s) => s.to_string(),
                StdinSource::ReadOsStdin => {
                    let mut bytes = Vec::new();
                    std::io::stdin()
                        .read_to_end(&mut bytes)
                        .map_err(|e| SqlExtractError::new(format!("cannot read SQL from stdin: {e}")))?;
                    String::from_utf8(bytes)
                        .map_err(|e| SqlExtractError::new(format!("cannot read SQL from stdin: invalid UTF-8 ({e})")))?
                }
                StdinSource::Forbidden => {
                    if inputs[idx + 1..].iter().any(|x| x == "-") {
                        return Err(SqlExtractError::new("stdin ('-') cannot be specified more than once"));
                    }
                    return Err(SqlExtractError::new("stdin ('-') requires 'stdin_text' in serve mode"));
                }
            };
            units.push(SqlInputUnit {
                label: "<stdin>".to_string(),
                match_names: vec!["-".to_string(), "<stdin>".to_string()],
                content,
            });
            continue;
        }

        let p = normalize_input_path(entry_str);
        let p_str = p.to_string_lossy().into_owned();
        let fs_p = resolve_fs_path(cwd, &p);
        if !fs_p.exists() {
            return Err(SqlExtractError::new(format!("SQL input path does not exist: {p_str}")));
        }
        if fs_p.is_dir() {
            let rd = std::fs::read_dir(&fs_p).map_err(|e| {
                SqlExtractError::new(format!("cannot list SQL directory {p_str}: {e}"))
            })?;
            let mut sql_files: Vec<(String, PathBuf, PathBuf)> = Vec::new();
            for dent_res in rd {
                let dent = dent_res.map_err(|e| {
                    SqlExtractError::new(format!("cannot list SQL directory {p_str}: {e}"))
                })?;
                let child = dent.path();
                if child.is_file() {
                    let Some(os_name) = child.file_name() else {
                        continue;
                    };
                    if let Some(fname) = os_name.to_str() {
                        if fname.to_ascii_lowercase().ends_with(".sql") {
                            sql_files.push((fname.to_string(), p.join(fname), fs_p.join(fname)));
                        }
                    } else if os_name.to_string_lossy().to_ascii_lowercase().ends_with(".sql") {
                        return Err(SqlExtractError::new(format!(
                            "cannot read SQL file with non-UTF-8 filename in directory {p_str}: {os_name:?}"
                        )));
                    }
                }
            }
            sql_files.sort_by(|a, b| a.0.cmp(&b.0));
            if sql_files.is_empty() {
                return Err(SqlExtractError::new(format!(
                    "directory contains no .sql migration files: {p_str}"
                )));
            }
            for (fname, logical_sf, fs_sf) in sql_files {
                let content = read_sql_file_raw(&fs_sf)?;
                units.push(SqlInputUnit {
                    label: fname.clone(),
                    match_names: vec![fname, logical_sf.to_string_lossy().into_owned()],
                    content,
                });
            }
        } else if fs_p.is_file() {
            let content = read_sql_file_raw(&fs_p)?;
            let label = p
                .file_name()
                .and_then(|s| s.to_str())
                .map(String::from)
                .unwrap_or_else(|| p_str.clone());
            units.push(SqlInputUnit {
                label: label.clone(),
                match_names: vec![label, p_str],
                content,
            });
        } else {
            return Err(SqlExtractError::new(format!(
                "SQL input path is neither a regular file nor a directory: {p_str}"
            )));
        }
    }

    Ok(units)
}

pub fn extract_sql_migration(
    inputs: &[String],
    stdin_src: StdinSource<'_>,
    dialect: Option<&str>,
    releases_path: Option<&Path>,
    allow_rollback: bool,
    horizon: Option<i64>,
    checks: Option<&[String]>,
    cwd: Option<&Path>,
) -> Result<String, SqlExtractError> {
    let manifest_opt = if let Some(rpath_raw) = releases_path {
        let rpath = normalize_input_path(&rpath_raw.to_string_lossy());
        let rpath_fs = resolve_fs_path(cwd, &rpath);
        if !rpath_fs.is_file() {
            return Err(SqlExtractError::new(format!(
                "releases manifest file not found: {}",
                rpath.display()
            )));
        }
        Some(manifest::parse_manifest(&rpath_fs)?)
    } else {
        None
    };

    let eff_dialect = match dialect {
        None => manifest_opt
            .as_ref()
            .and_then(|m| m.dialect.clone())
            .unwrap_or_else(|| "postgres".to_string()),
        Some(d) => {
            let dl = d.to_ascii_lowercase();
            if !SUPPORTED_DIALECTS.contains(&dl.as_str()) {
                return Err(SqlExtractError::new(format!(
                    "unsupported SQL dialect {}; expected one of {}",
                    py_repr(d),
                    SUPPORTED_DIALECTS.join(", ")
                )));
            }
            dl
        }
    };

    let eff_allow_rollback =
        allow_rollback || manifest_opt.as_ref().and_then(|m| m.allow_rollback).unwrap_or(false);

    let eff_horizon = if horizon.is_some() {
        horizon
    } else {
        manifest_opt.as_ref().and_then(|m| m.horizon)
    };
    if let Some(h) = eff_horizon {
        if !(0..=MAX_HORIZON).contains(&h) {
            return Err(SqlExtractError::new(format!(
                "horizon must be an integer in 0..{MAX_HORIZON}, got {h}"
            )));
        }
    }

    let eff_checks: Option<Vec<String>> = if let Some(chk) = checks {
        Some(normalize_checks(chk, "checks")?)
    } else if let Some(m) = &manifest_opt {
        m.checks.clone()
    } else {
        None
    };

    let units = collect_sql_inputs(inputs, stdin_src, cwd)?;
    let mut ext = extractor::SqlMigrationExtractor::new(eff_dialect);
    if let Some(m) = &manifest_opt {
        if !m.tables.is_empty() {
            ext.load_manifest_tables(m)?;
        }
    }
    for unit in &units {
        ext.process_unit(unit)?;
    }

    ext.build_sqlm(
        manifest_opt.as_ref(),
        eff_allow_rollback,
        eff_horizon,
        eff_checks.as_deref(),
    )
}

fn err_sql_extract(msg: impl Into<String>) -> (bool, Json) {
    (
        false,
        Json::Object(vec![
            ("error_kind".to_string(), Json::Str("sql_extract".to_string())),
            ("message".to_string(), Json::Str(msg.into())),
        ]),
    )
}

fn json_py_repr(j: &Json) -> String {
    match j {
        Json::Null => "None".to_string(),
        Json::Bool(true) => "True".to_string(),
        Json::Bool(false) => "False".to_string(),
        Json::Int(n) => n.to_string(),
        Json::Float(f) => f.to_string(),
        Json::Str(s) => py_repr(s),
        _ => j.to_json_string(),
    }
}

pub fn handle_sql_extract(payload: &Json) -> (bool, Json) {
    let inputs_arr = match payload.get("inputs") {
        Some(Json::Array(a)) => a,
        Some(other) => {
            return err_sql_extract(format!(
                "inputs must be a sequence of file/directory paths or '-': {}",
                json_py_repr(other)
            ))
        }
        None => return err_sql_extract("no SQL input files or directories provided"),
    };
    let mut inputs = Vec::with_capacity(inputs_arr.len());
    for entry in inputs_arr {
        match entry.as_str() {
            Some(s) => inputs.push(s.to_string()),
            None => return err_sql_extract(format!("invalid SQL input path {}", json_py_repr(entry))),
        }
    }

    let stdin_text = match payload.get("stdin_text") {
        None | Some(Json::Null) => None,
        Some(Json::Str(s)) => Some(s.as_str()),
        Some(_) => return err_sql_extract("invalid 'stdin_text' in sql-extract payload"),
    };

    let dialect = match payload.get("dialect") {
        None | Some(Json::Null) => None,
        Some(Json::Str(s)) => Some(s.as_str()),
        Some(other) => {
            return err_sql_extract(format!(
                "unsupported SQL dialect {}; expected one of {}",
                json_py_repr(other),
                SUPPORTED_DIALECTS.join(", ")
            ))
        }
    };

    let releases_path_buf: Option<PathBuf> = match payload.get("releases_path") {
        None | Some(Json::Null) => None,
        Some(Json::Str(s)) => Some(PathBuf::from(s)),
        Some(other) => {
            return err_sql_extract(format!(
                "invalid releases_path {}",
                json_py_repr(other)
            ))
        }
    };

    let allow_rollback = match payload.get("allow_rollback") {
        None | Some(Json::Null) => false,
        Some(Json::Bool(b)) => *b,
        Some(other) => {
            return err_sql_extract(format!(
                "allow_rollback must be a boolean, got {}",
                json_py_repr(other)
            ))
        }
    };

    let horizon: Option<i64> = match payload.get("horizon") {
        None | Some(Json::Null) => None,
        Some(Json::Int(n)) => Some(*n),
        Some(other) => {
            return err_sql_extract(format!(
                "horizon must be an integer in 0..{MAX_HORIZON}, got {}",
                json_py_repr(other)
            ))
        }
    };

    let checks_vec: Option<Vec<String>> = match payload.get("checks") {
        None | Some(Json::Null) => None,
        Some(Json::Str(s)) => Some(vec![s.clone()]),
        Some(Json::Array(arr)) => {
            let mut v = Vec::with_capacity(arr.len());
            for item in arr {
                match item.as_str() {
                    Some(s) => v.push(s.to_string()),
                    None => {
                        return err_sql_extract(format!(
                            "checks: check policy name must be a string, got {}",
                            json_py_repr(item)
                        ))
                    }
                }
            }
            Some(v)
        }
        Some(other) => {
            return err_sql_extract(format!("checks: invalid checks parameter {}", json_py_repr(other)))
        }
    };

    let cwd_buf: Option<PathBuf> = match payload.get("cwd") {
        None | Some(Json::Null) => None,
        Some(Json::Str(s)) => Some(PathBuf::from(s)),
        Some(_) => return err_sql_extract("invalid 'cwd' in sql-extract payload"),
    };

    let stdin_src = match stdin_text {
        Some(s) => StdinSource::Provided(s),
        None => StdinSource::Forbidden,
    };

    match extract_sql_migration(
        &inputs,
        stdin_src,
        dialect,
        releases_path_buf.as_deref(),
        allow_rollback,
        horizon,
        checks_vec.as_deref(),
        cwd_buf.as_deref(),
    ) {
        Ok(sqlm) => (
            true,
            Json::Object(vec![
                ("ok".to_string(), Json::Bool(true)),
                ("sqlm".to_string(), Json::Str(sqlm)),
            ]),
        ),
        Err(e) => err_sql_extract(e.0),
    }
}

pub fn run_sql_extract_cli(args: &[String]) -> ExitCode {
    let mut inputs: Vec<String> = Vec::new();
    let mut dialect: Option<String> = None;
    let mut releases_path: Option<PathBuf> = None;
    let mut allow_rollback = false;
    let mut horizon: Option<i64> = None;
    let mut checks: Vec<String> = Vec::new();
    let mut has_checks = false;
    let mut out_path: Option<PathBuf> = None;

    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--dialect" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("[xiryu] ERROR: missing value for --dialect");
                    return ExitCode::from(2);
                };
                dialect = Some(v.clone());
            }
            "--releases" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("[xiryu] ERROR: missing value for --releases");
                    return ExitCode::from(2);
                };
                releases_path = Some(PathBuf::from(v));
            }
            "--allow-rollback" => {
                allow_rollback = true;
            }
            "--horizon" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("[xiryu] ERROR: missing value for --horizon");
                    return ExitCode::from(2);
                };
                match v.parse::<i64>() {
                    Ok(n) => horizon = Some(n),
                    Err(_) => {
                        eprintln!("[xiryu] ERROR: invalid --horizon value: {v}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--checks" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("[xiryu] ERROR: missing value for --checks");
                    return ExitCode::from(2);
                };
                has_checks = true;
                checks.push(v.clone());
            }
            "-o" | "--output" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("[xiryu] ERROR: missing value for -o/--output");
                    return ExitCode::from(2);
                };
                out_path = Some(PathBuf::from(v));
            }
            "-" => {
                inputs.push("-".to_string());
            }
            other if other.starts_with('-') => {
                eprintln!("[xiryu] ERROR: unknown argument {other}");
                return ExitCode::from(2);
            }
            other => {
                inputs.push(other.to_string());
            }
        }
        i += 1;
    }

    let checks_opt = if has_checks { Some(checks.as_slice()) } else { None };
    let sqlm_text = match extract_sql_migration(
        &inputs,
        StdinSource::ReadOsStdin,
        dialect.as_deref(),
        releases_path.as_deref(),
        allow_rollback,
        horizon,
        checks_opt,
        None,
    ) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("[xiryu] ERROR: {}", one_line_text(&e.0, 2000));
            return ExitCode::from(2);
        }
    };

    if let Some(op) = out_path {
        if let Some(parent) = op.parent() {
            if !parent.as_os_str().is_empty() {
                if let Err(e) = std::fs::create_dir_all(parent) {
                    eprintln!("[xiryu] ERROR: cannot write {}: {e}", op.display());
                    return ExitCode::from(2);
                }
            }
        }
        if let Err(e) = std::fs::write(&op, sqlm_text.as_bytes()) {
            eprintln!("[xiryu] ERROR: cannot write {}: {e}", op.display());
            return ExitCode::from(2);
        }
        println!("[domain-sql-extract] Wrote {}", op.display());
    } else {
        print!("{sqlm_text}");
    }
    ExitCode::SUCCESS
}

#[cfg(test)]
mod tests {
    use super::*;

    fn extract_stdin(sql: &str, dialect: Option<&str>, allow_rollback: bool) -> Result<String, SqlExtractError> {
        extract_sql_migration(
            &["-".to_string()],
            StdinSource::Provided(sql),
            dialect,
            None,
            allow_rollback,
            None,
            None,
            None,
        )
    }

    #[test]
    fn extracts_pg_create_table_and_concurrent_index() {
        let sql = "CREATE TABLE users (id INT PRIMARY KEY, email VARCHAR(255) NOT NULL);\n\
                   CREATE INDEX CONCURRENTLY idx_users_email ON users (email);\n";
        let out = extract_stdin(sql, Some("postgres"), false).expect("extract should succeed");
        assert!(out.contains("dialect postgres\n"), "got:\n{out}");
        assert!(out.contains("table users {"));
        assert!(out.contains("create_index users.email concurrently"));
    }

    #[test]
    fn rejects_pg_concurrently_inside_tx_and_serial_in_alter() {
        let err_idx = extract_stdin(
            "BEGIN;\nCREATE TABLE users (id INT PRIMARY KEY, email TEXT);\nCREATE INDEX CONCURRENTLY idx_u ON users (email);\nCOMMIT;\n",
            Some("postgres"),
            false,
        )
        .unwrap_err();
        assert!(err_idx.0.contains("CONCURRENTLY"), "unexpected: {}", err_idx.0);

        let err_ser = extract_stdin(
            "CREATE TABLE users (id INT PRIMARY KEY);\nALTER TABLE users ADD COLUMN seq BIGSERIAL;\n",
            Some("postgres"),
            false,
        )
        .unwrap_err();
        assert!(err_ser.0.contains("SERIAL"), "unexpected: {}", err_ser.0);
    }

    #[test]
    fn extracts_mysql_modify_and_instant_lock_none() {
        let sql = "CREATE TABLE orders (id BIGINT PRIMARY KEY, note VARCHAR(100) NOT NULL) ENGINE=InnoDB;\n\
                   ALTER TABLE orders ADD COLUMN status VARCHAR(32) DEFAULT 'new', ALGORITHM=INSTANT, LOCK=NONE;\n\
                   ALTER TABLE orders MODIFY COLUMN note VARCHAR(100) NULL;\n";
        let out = extract_stdin(sql, Some("mysql"), false).expect("mysql extract should succeed");
        assert!(out.contains("dialect mysql\n"), "got:\n{out}");
        assert!(out.contains("add_column orders.status"), "got:\n{out}");
        assert!(out.contains("drop_not_null orders.note"), "got:\n{out}");
    }

    #[test]
    fn rejects_nul_byte_and_bare_cr() {
        let err_nul = extract_stdin("SELECT 1;\0", Some("postgres"), false).unwrap_err();
        assert!(err_nul.0.contains("NUL"), "unexpected: {}", err_nul.0);

        let err_cr = extract_stdin("CREATE TABLE t (id INT PRIMARY KEY);\rCREATE TABLE u (id INT PRIMARY KEY);\n", Some("postgres"), false)
            .unwrap_err();
        assert!(err_cr.0.contains("CR") || err_cr.0.contains("carriage"), "unexpected: {}", err_cr.0);
    }

    #[test]
    fn parses_manifest_and_rolling_deploy_pragma() {
        let manifest_src = r#"
[[releases]]
name = "v1"
reads = ["users.id", "users.email"]
writes = ["users.id"]

[[releases]]
name = "v2"
reads = ["users.id", "users.email_v2"]
writes = ["users.email_v2"]
"#;
        let tmp = std::env::temp_dir().join(format!("xiryu_sql_test_{}.toml", std::process::id()));
        std::fs::write(&tmp, manifest_src).unwrap();
        let sql = "CREATE TABLE users (id INT PRIMARY KEY, email TEXT, email_v2 TEXT);\n\
                   -- xiryu: rolling_deploy v1 -> v2\n\
                   ALTER TABLE users DROP COLUMN email;\n";
        let res = extract_sql_migration(
            &["-".to_string()],
            StdinSource::Provided(sql),
            Some("postgres"),
            Some(&tmp),
            false,
            None,
            None,
            None,
        );
        let _ = std::fs::remove_file(&tmp);
        let out = res.expect("manifest extract should succeed");
        assert!(out.contains("release v1 {\n  reads: [users.id, users.email]\n  writes: [users.id]\n}"), "got:\n{out}");
        assert!(out.contains("rolling_deploy v1 -> v2"), "got:\n{out}");
    }

    #[test]
    fn rejects_multibyte_utf8_in_lexer_without_panicking() {
        for sql in [
            "\u{feff}CREATE TABLE u (id INT PRIMARY KEY);\n",
            "CREATE TABLE u (id INT PRIMARY KEY)\u{ff1b}\n",
            "CREATE TABLE u (id INT PRIMARY KEY, n TEXT DEFAULT \u{20ac});\n",
            "CREATE TABLE u (id INT PRIMARY KEY); \u{1f600}\n",
            "CREATE TABLE u (id INT PRIMARY KEY) =é;\n",
        ] {
            let err = extract_stdin(sql, Some("postgres"), false).unwrap_err();
            assert!(!err.0.is_empty());
        }
        assert!(extract_stdin("CREATE TABLE u (id INT PRIMARY KEY, n INT DEFAULT =é);\n", Some("postgres"), false).is_ok());
    }

    #[test]
    fn rejects_duplicate_json_keys_in_manifest() {
        let tmp = std::env::temp_dir().join(format!("xiryu_sql_dup_{}.json", std::process::id()));
        std::fs::write(&tmp, r#"{"allow_rollback": true, "allow_rollback": false}"#).unwrap();
        let res = extract_sql_migration(
            &["-".to_string()],
            StdinSource::Provided("CREATE TABLE u (id INT PRIMARY KEY);\n"),
            Some("postgres"),
            Some(&tmp),
            false,
            None,
            None,
            None,
        );
        let _ = std::fs::remove_file(&tmp);
        let err = res.unwrap_err();
        assert!(err.0.contains("duplicate JSON key 'allow_rollback'"), "got: {}", err.0);
    }

    #[test]
    fn serve_rejects_stdin_without_reading_os_stdin() {
        let payload = Json::Object(vec![
            ("inputs".to_string(), Json::Array(vec![Json::Str("-".to_string()), Json::Str("-".to_string())])),
            ("stdin_text".to_string(), Json::Null),
        ]);
        let (ok, resp) = handle_sql_extract(&payload);
        assert!(!ok);
        assert_eq!(resp.get("error_kind").and_then(Json::as_str), Some("sql_extract"));
        let msg = resp.get("message").and_then(Json::as_str).unwrap();
        assert!(msg.contains("stdin ('-') cannot be specified more than once"), "got: {msg}");
    }

    #[test]
    fn normalizes_dot_and_trailing_slash_paths() {
        assert_eq!(normalize_input_path("./mig"), PathBuf::from("mig"));
        assert_eq!(normalize_input_path("ok.sql/"), PathBuf::from("ok.sql"));
        assert_eq!(normalize_input_path("./mig/002.sql"), PathBuf::from("mig/002.sql"));
        assert_eq!(normalize_input_path("."), PathBuf::from("."));
        assert_eq!(normalize_input_path(""), PathBuf::from("."));
    }

    #[cfg(unix)]
    #[test]
    fn rejects_non_utf8_sql_filename_in_dir() {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;
        let dir = std::env::temp_dir().join(format!("xiryu_nonutf_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("001_init.sql"), b"CREATE TABLE u (id INT PRIMARY KEY);\n").unwrap();
        let bad_name = OsStr::from_bytes(b"002_\xff.sql");
        if let Err(e) = std::fs::write(dir.join(bad_name), b"DROP TABLE u;\n") {
            let _ = std::fs::remove_dir_all(&dir);
            // APFS / HFS+ refuse non-UTF-8 file names with EILSEQ (92 on macOS), so such an input cannot
            // exist there. Any other failure, or this one on another OS, is still a test failure.
            if cfg!(target_os = "macos") && e.raw_os_error() == Some(92) {
                return;
            }
            panic!("cannot create the non-UTF-8 file name: {e}");
        }
        let res = extract_sql_migration(
            &[dir.to_string_lossy().into_owned()],
            StdinSource::Forbidden,
            Some("postgres"),
            None,
            false,
            None,
            None,
            None,
        );
        let _ = std::fs::remove_dir_all(&dir);
        let err = res.unwrap_err();
        assert!(err.0.contains("non-UTF-8"), "got: {}", err.0);
    }
}
