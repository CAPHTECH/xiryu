//! `#:` annotation reader (structured doc and traceability comments) for `.xry` and declarative `.dsl`
//! specs: a port of `xiryu-forge/annotation_reader.py` (Issue #137 P4a).
//!
//! An annotation block is a run of `#:` lines right before a declaration. The reader never changes what
//! the spec means: it runs after the spec parsed, walks the same lines (and `include`s) again and attaches
//! each block to its declaration. Every malformed or misplaced block is an [`AnnotationError`]
//! (`[xiryu] ANNOTATION ERROR`, exit 2), with the same text as the Python reader.
//!
//! `role` / `api` / `params` (reserved for later stages) are rejected, as in Python, so the
//! `TargetAnnotation` fields of that name (always unset there) are not carried here.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Component, Path, PathBuf};

use xiryu_decl_ir::expr::{relpath_display, split_spec_lines, strip_line_comment};
use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::py_text::{py_decimal, py_isspace, py_repr, py_strip};
use xiryu_decl_ir::schema::{is_non_renameable_keyword, RENAMEABLE_KEYWORDS_ORDER};
use xiryu_decl_ir::{DeclError, DeclarativeSchema, VarKind, VarValues};

use crate::cnf::{DeclKind, Spec, Val};

/// Fail-closed annotation syntax or semantic error (`annotation_reader.AnnotationError`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AnnotationError {
    pub file: Option<String>,
    pub line: usize,
    pub message: String,
    /// The `include`s nest deeper than [`MAX_INCLUDE_DEPTH`]: Python's `RecursionError`, which `trace
    /// check` reports as a resource limit rather than as an annotation error.
    pub recursion_limit: bool,
}

impl AnnotationError {
    fn new(file: Option<&str>, line: usize, message: impl Into<String>) -> Self {
        Self {
            file: file.map(str::to_owned),
            line,
            message: message.into(),
            recursion_limit: false,
        }
    }

    fn recursion_limit() -> Self {
        Self {
            file: None,
            line: 0,
            message: "maximum recursion depth exceeded".into(),
            recursion_limit: true,
        }
    }
}

impl std::fmt::Display for AnnotationError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self.file.as_deref().filter(|s| !s.is_empty()) {
            Some(file) => write!(f, "{file}:{}: {}", self.line, self.message),
            None => write!(f, "line {}: {}", self.line, self.message),
        }
    }
}

type AResult<T> = Result<T, AnnotationError>;

/// One annotation block and the declaration it is attached to (`annotation_reader.TargetAnnotation`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TargetAnnotation {
    pub target_kind: String,
    pub target_name: Option<String>,
    pub directive: String,
    pub prop_group: Option<String>,
    pub prop_index: Option<usize>,
    pub file: Option<String>,
    pub line: usize,
    pub doc_label: Option<String>,
    pub id: Option<String>,
    /// `values:` of an enum / `states` block, in the order written.
    pub values: Option<Vec<(String, String)>>,
    pub refs: Vec<String>,
    pub src: Vec<String>,
    /// `x.<ns>.<key>` extension keys, in the order written.
    pub ext: Vec<(String, String)>,
}

/// Every annotation of a spec, by what it annotates (`annotation_reader.SpecAnnotations`).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SpecAnnotations {
    /// `(group, index)`: group `forbid` (also `invariant`), `eventually` or `always_eventually`, index in
    /// the parsed spec's list of that group.
    pub by_property: HashMap<(String, usize), TargetAnnotation>,
    pub by_var: HashMap<String, TargetAnnotation>,
    pub by_action: HashMap<String, TargetAnnotation>,
    pub by_loc: HashMap<(Option<String>, usize), TargetAnnotation>,
    pub by_id: HashMap<String, TargetAnnotation>,
    /// Where a `.dsl` declares each property, annotated or not. Default properties have no line.
    pub property_lines: HashMap<(String, usize), PropertyLine>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PropertyLine {
    pub file: Option<String>,
    pub line: usize,
    /// The expression, or the whole line of a property macro.
    pub text: String,
}

const XRY_DIRECTIVE_WORDS: &[&str] = &[
    "include", "mode", "steps", "var", "enum", "int", "init", "rule", "assume", "trans", "action", "forbid",
    "invariant", "eventually", "always_eventually", "fair", "weak_fair", "strong_fair",
];
/// `bmc_compiler.RESERVED`.
const XRY_RESERVED: &[&str] = &["not", "and", "or", "next", "unchanged", "havoc", "true", "false"];

fn xry_annotatable(head: &str) -> Option<&'static str> {
    Some(match head {
        // Issue #119: a `map` / `set` / `rel` line is annotated like a variable; every cell inherits the block.
        "var" | "enum" | "int" | "map" | "set" | "rel" => "var",
        "action" => "action",
        "init" => "init",
        "rule" | "assume" => "assume",
        "trans" => "trans",
        "forbid" | "invariant" | "eventually" | "always_eventually" => "property",
        "fair" | "weak_fair" | "strong_fair" => "fairness",
        _ => return None,
    })
}

fn dsl_annotatable(canon: &str) -> Option<&'static str> {
    Some(match canon {
        "states" | "flags" | "records" | "var" | "counter" | "int" | "enum" => "var",
        "user" => "user",
        "pool" | "queue" | "bag" | "map" | "set" | "rel" | "struct" => "container",
        "init" => "init",
        "assume" | "rule" => "assume",
        "deny" => "deny",
        "transition" | "action" => "action",
        "trans" => "trans",
        "forbid" | "eventually" | "always_eventually" => "property",
        "fair" | "weak_fair" | "strong_fair" => "fairness",
        _ => return None,
    })
}

const UNNAMED_ID_KINDS: &[&str] = &["property", "init", "assume", "trans", "fairness", "deny"];
const RESERVED_KEYS: &[&str] = &["role", "api", "params"];

// ------------------------------------------------------------------ lexical helpers

fn is_lower(c: char) -> bool {
    c.is_ascii_lowercase()
}

fn is_seg_char(c: char) -> bool {
    c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_'
}

/// `[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*` at the start of `s`: its byte length.
fn key_token_len(s: &str) -> Option<usize> {
    let b = s.as_bytes();
    if !b.first().is_some_and(|&c| is_lower(c as char)) {
        return None;
    }
    let mut i = 1;
    while i < b.len() && is_seg_char(b[i] as char) {
        i += 1;
    }
    while i + 1 < b.len() && b[i] == b'.' && is_lower(b[i + 1] as char) {
        i += 2;
        while i < b.len() && is_seg_char(b[i] as char) {
            i += 1;
        }
    }
    Some(i)
}

/// `^(<key>):(?=\s|$)`: (end of the match, key).
fn match_key(s: &str) -> Option<(usize, &str)> {
    let n = key_token_len(s)?;
    let rest = s[n..].strip_prefix(':')?;
    match rest.chars().next() {
        None => Some((n + 1, &s[..n])),
        Some(c) if py_isspace(c) => Some((n + 1, &s[..n])),
        _ => None,
    }
}

fn is_ext_key(key: &str) -> bool {
    let Some(rest) = key.strip_prefix("x.") else {
        return false;
    };
    let parts: Vec<&str> = rest.split('.').collect();
    parts.len() >= 2
        && parts.iter().all(|p| {
            p.chars().next().is_some_and(is_lower) && p.chars().all(is_seg_char)
        })
}

fn is_ident(s: &str) -> bool {
    let mut it = s.chars();
    it.next().is_some_and(|c| c.is_ascii_alphabetic() || c == '_') && it.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// `^(?:F|E|AE)[0-9]+$`.
fn is_reserved_positional_id(s: &str) -> bool {
    let digits = s.strip_prefix("AE").or_else(|| s.strip_prefix('F')).or_else(|| s.strip_prefix('E'));
    digits.is_some_and(|d| !d.is_empty() && d.bytes().all(|c| c.is_ascii_digit()))
}

fn bad_escape(file: Option<&str>, line: usize, nxt: char, what: &str) -> AnnotationError {
    AnnotationError::new(file, line, format!("unsupported escape sequence '\\{nxt}' in {what}"))
}

/// `"..."` starting at byte `start` (a `"`), with only `\"` and `\\` escapes: (decoded, end byte).
fn quoted_string(raw: &str, start: usize, file: Option<&str>, line: usize) -> AResult<(String, usize)> {
    let mut out = String::new();
    let mut it = raw[start + 1..].char_indices().map(|(i, c)| (i + start + 1, c)).peekable();
    while let Some((i, ch)) = it.next() {
        if ch == '\\' {
            let Some((_, nxt)) = it.next() else {
                return Err(AnnotationError::new(file, line, "trailing backslash in quoted annotation value"));
            };
            if nxt == '"' || nxt == '\\' {
                out.push(nxt);
                continue;
            }
            return Err(bad_escape(file, line, nxt, "annotation value"));
        }
        if ch == '"' {
            return Ok((out, i + 1));
        }
        out.push(ch);
    }
    Err(AnnotationError::new(file, line, "unclosed double-quoted string in annotation"))
}

/// Split a `key: val   key2: val2` annotation line outside double quotes (`_split_kv_line`).
fn split_kv_line(text: &str, file: Option<&str>, line: usize) -> AResult<Vec<(String, String)>> {
    let Some((end0, key0)) = match_key(text) else {
        return Err(AnnotationError::new(
            file,
            line,
            format!("expected `<key>: <value>` in annotation line {}", py_repr(text)),
        ));
    };
    let mut bounds: Vec<(usize, usize, &str)> = vec![(0, end0, key0)];
    let chars: Vec<(usize, char)> = text.char_indices().collect();
    let pos_of = |byte: usize| chars.partition_point(|&(b, _)| b < byte);
    let byte_at = |k: usize| chars.get(k).map_or(text.len(), |&(b, _)| b);
    let mut k = pos_of(end0);
    let mut in_quotes = false;
    while k < chars.len() {
        let ch = chars[k].1;
        if in_quotes {
            if ch == '\\' {
                let Some(&(_, nxt)) = chars.get(k + 1) else {
                    return Err(AnnotationError::new(file, line, "trailing backslash in quoted annotation value"));
                };
                if nxt != '"' && nxt != '\\' {
                    return Err(bad_escape(file, line, nxt, "annotation value"));
                }
                k += 2;
                continue;
            }
            if ch == '"' {
                in_quotes = false;
            }
            k += 1;
            continue;
        }
        if ch == '"' {
            in_quotes = true;
            k += 1;
            continue;
        }
        if py_isspace(ch) {
            let mut j = k;
            while j < chars.len() && py_isspace(chars[j].1) {
                j += 1;
            }
            let jb = byte_at(j);
            if let Some((len, key)) = match_key(&text[jb..]) {
                bounds.push((jb, jb + len, key));
                k = pos_of(jb + len);
                continue;
            }
            k = j;
            continue;
        }
        k += 1;
    }
    if in_quotes {
        return Err(AnnotationError::new(file, line, "unclosed double-quoted string in annotation"));
    }
    let mut out = Vec::with_capacity(bounds.len());
    for (idx, &(_ks, ke, key)) in bounds.iter().enumerate() {
        let val_end = bounds.get(idx + 1).map_or(text.len(), |b| b.0);
        let val = py_strip(&text[ke..val_end]);
        if val.is_empty() {
            return Err(AnnotationError::new(file, line, format!("empty value for annotation key {}", py_repr(key))));
        }
        out.push((key.to_owned(), val.to_owned()));
    }
    Ok(out)
}

/// Return the 1-based line number of the first `#:` annotation line in `dsl` containing `target_key`
/// outside double quotes, including malformed lines where `split_kv_line` fails (e.g. empty value).
pub(crate) fn find_annotation_key_in_dsl(dsl: &str, target_key: &str) -> Option<usize> {
    for (idx, line) in dsl.lines().enumerate() {
        let Some(after_marker) = line.trim_start_matches(py_isspace).strip_prefix("#:") else {
            continue;
        };
        let body = py_strip(after_marker);
        if let Ok(pairs) = split_kv_line(body, None, idx + 1) {
            if pairs.iter().any(|(k, _)| k == target_key) {
                return Some(idx + 1);
            }
            continue;
        }
        let chars: Vec<(usize, char)> = body.char_indices().collect();
        let pos_of = |byte: usize| chars.partition_point(|&(b, _)| b < byte);
        let byte_at = |i: usize| chars.get(i).map_or(body.len(), |&(b, _)| b);
        let mut k = 0usize;
        if let Some((end0, key0)) = match_key(body) {
            if key0 == target_key {
                return Some(idx + 1);
            }
            k = pos_of(end0);
        }
        let mut in_quotes = false;
        while k < chars.len() {
            let ch = chars[k].1;
            if in_quotes {
                if ch == '\\' {
                    k += if k + 1 < chars.len() { 2 } else { 1 };
                    continue;
                }
                if ch == '"' {
                    in_quotes = false;
                }
                k += 1;
                continue;
            }
            if ch == '"' {
                in_quotes = true;
                k += 1;
                continue;
            }
            if py_isspace(ch) {
                let mut j = k;
                while j < chars.len() && py_isspace(chars[j].1) {
                    j += 1;
                }
                let jb = byte_at(j);
                if let Some((len, key)) = match_key(&body[jb..]) {
                    if key == target_key {
                        return Some(idx + 1);
                    }
                    k = pos_of(jb + len);
                    continue;
                }
                k = j;
                continue;
            }
            k += 1;
        }
    }
    None
}

fn single_value(raw: &str, allow_quotes: bool, key: &str, file: Option<&str>, line: usize) -> AResult<String> {
    let v = py_strip(raw);
    if v.is_empty() {
        return Err(AnnotationError::new(file, line, format!("empty value for annotation key {}", py_repr(key))));
    }
    if v.starts_with('"') {
        if !allow_quotes {
            return Err(AnnotationError::new(file, line, format!("annotation key {} value cannot be quoted", py_repr(key))));
        }
        let (decoded, end) = quoted_string(v, 0, file, line)?;
        if end != v.len() {
            return Err(AnnotationError::new(
                file,
                line,
                format!("unexpected trailing text after quoted value for {}", py_repr(key)),
            ));
        }
        return Ok(decoded);
    }
    if v.contains('"') {
        return Err(AnnotationError::new(file, line, format!("unexpected '\"' in unquoted value for {}", py_repr(key))));
    }
    Ok(v.to_owned())
}

/// A space- or comma-separated list of tokens / quoted strings (`ref:`, `src:`).
fn ref_or_src_list(raw: &str, key: &str, file: Option<&str>, line: usize) -> AResult<Vec<String>> {
    let s = py_strip(raw);
    if s.is_empty() {
        return Err(AnnotationError::new(file, line, format!("empty value for annotation key {}", py_repr(key))));
    }
    let empty = || AnnotationError::new(file, line, format!("empty element in `{key}` list"));
    let chars: Vec<(usize, char)> = s.char_indices().collect();
    let n = chars.len();
    let byte_at = |k: usize| chars.get(k).map_or(s.len(), |&(b, _)| b);
    let mut items = Vec::new();
    let mut i = 0usize;
    let mut expect_item_after_comma = false;
    while i < n {
        while i < n && py_isspace(chars[i].1) {
            i += 1;
        }
        if i >= n {
            break;
        }
        if chars[i].1 == ',' {
            return Err(empty());
        }
        if chars[i].1 == '"' {
            let (decoded, next_b) = quoted_string(s, chars[i].0, file, line)?;
            let next_i = chars.partition_point(|&(b, _)| b < next_b);
            if next_i < n && !(py_isspace(chars[next_i].1) || chars[next_i].1 == ',') {
                return Err(AnnotationError::new(
                    file,
                    line,
                    format!("unexpected text after quoted element in `{key}` list"),
                ));
            }
            items.push(decoded);
            i = next_i;
        } else {
            let start = i;
            while i < n && !py_isspace(chars[i].1) && chars[i].1 != ',' {
                if chars[i].1 == '"' {
                    return Err(AnnotationError::new(
                        file,
                        line,
                        format!("unexpected '\"' in unquoted element in `{key}` list"),
                    ));
                }
                i += 1;
            }
            items.push(s[byte_at(start)..byte_at(i)].to_owned());
        }
        expect_item_after_comma = false;
        while i < n && py_isspace(chars[i].1) {
            i += 1;
        }
        if i < n && chars[i].1 == ',' {
            i += 1;
            expect_item_after_comma = true;
        }
    }
    if expect_item_after_comma || items.is_empty() {
        return Err(empty());
    }
    Ok(items)
}

/// Comma-separated `k=v` pairs outside quotes, in order (`values:`).
fn values_map(raw: &str, file: Option<&str>, line: usize) -> AResult<Vec<(String, String)>> {
    let s = py_strip(raw);
    if s.is_empty() {
        return Err(AnnotationError::new(file, line, "empty value for `values` annotation"));
    }
    let mut segs: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut in_quotes = false;
    let mut it = s.chars().peekable();
    while let Some(ch) = it.next() {
        if in_quotes {
            if ch == '\\' {
                let Some(nxt) = it.next() else {
                    return Err(AnnotationError::new(file, line, "trailing backslash in `values` entry"));
                };
                if nxt != '"' && nxt != '\\' {
                    return Err(bad_escape(file, line, nxt, "`values`"));
                }
                cur.push(ch);
                cur.push(nxt);
                continue;
            }
            if ch == '"' {
                in_quotes = false;
            }
            cur.push(ch);
            continue;
        }
        match ch {
            '"' => {
                in_quotes = true;
                cur.push(ch);
            }
            ',' => {
                segs.push(py_strip(&cur).to_owned());
                cur.clear();
            }
            _ => cur.push(ch),
        }
    }
    if in_quotes {
        return Err(AnnotationError::new(file, line, "unclosed double-quoted string in `values`"));
    }
    segs.push(py_strip(&cur).to_owned());
    let mut out: Vec<(String, String)> = Vec::new();
    for seg in &segs {
        if seg.is_empty() {
            return Err(AnnotationError::new(file, line, "empty element in `values` list"));
        }
        let Some((lhs_raw, rhs_raw)) = seg.split_once('=') else {
            return Err(AnnotationError::new(file, line, format!("`values` entry {} must have `=`", py_repr(seg))));
        };
        let lhs = py_strip(lhs_raw);
        let rhs = py_strip(rhs_raw);
        if lhs.is_empty() || lhs.contains('"') {
            return Err(AnnotationError::new(file, line, format!("invalid key {} in `values` entry", py_repr(lhs))));
        }
        if rhs.is_empty() {
            return Err(AnnotationError::new(file, line, format!("empty label for value {} in `values`", py_repr(lhs))));
        }
        let rhs = single_value(rhs, true, "values", file, line)?;
        if out.iter().any(|(k, _)| k == lhs) {
            return Err(AnnotationError::new(file, line, format!("duplicate key {} in `values`", py_repr(lhs))));
        }
        out.push((lhs.to_owned(), rhs));
    }
    Ok(out)
}

// ------------------------------------------------------------------ `src:` paths

/// `ntpath.splitroot(p)` (the pure-Python version, as on POSIX): (drive, root, rest).
fn nt_splitroot(p: &str) -> (&str, &str, &str) {
    let normp: Vec<char> = p.chars().map(|c| if c == '/' { '\\' } else { c }).collect();
    let byte = |k: usize| p.char_indices().nth(k).map_or(p.len(), |(b, _)| b);
    if normp.first() == Some(&'\\') {
        if normp.get(1) == Some(&'\\') {
            let head: String = normp.iter().take(8).collect::<String>().to_uppercase();
            let start = if head == "\\\\?\\UNC\\" { 8 } else { 2 };
            let find = |from: usize| (from..normp.len()).find(|&k| normp[k] == '\\');
            let Some(index) = find(start) else {
                return (p, "", "");
            };
            let Some(index2) = find(index + 1) else {
                return (p, "", "");
            };
            let (b2, b3) = (byte(index2), byte(index2 + 1));
            return (&p[..b2], &p[b2..b3], &p[b3..]);
        }
        return ("", &p[..1], &p[1..]);
    }
    if normp.get(1) == Some(&':') {
        let b2 = byte(2);
        if normp.get(2) == Some(&'\\') {
            let b3 = byte(3);
            return (&p[..b2], &p[b2..b3], &p[b3..]);
        }
        return (&p[..b2], "", &p[b2..]);
    }
    ("", "", p)
}

/// `ntpath.normpath(p)` (the pure-Python version).
fn nt_normpath(path: &str) -> String {
    let path = path.replace('/', "\\");
    let (drive, root, rest) = nt_splitroot(&path);
    let prefix = format!("{drive}{root}");
    let mut comps: Vec<&str> = rest.split('\\').collect();
    let mut i = 0usize;
    while i < comps.len() {
        if comps[i].is_empty() || comps[i] == "." {
            comps.remove(i);
        } else if comps[i] == ".." {
            if i > 0 && comps[i - 1] != ".." {
                comps.drain(i - 1..=i);
                i -= 1;
            } else if i == 0 && !root.is_empty() {
                comps.remove(i);
            } else {
                i += 1;
            }
        } else {
            i += 1;
        }
    }
    if prefix.is_empty() && comps.is_empty() {
        comps.push(".");
    }
    format!("{prefix}{}", comps.join("\\"))
}

/// `posixpath.normpath(p)`.
pub(crate) fn posix_normpath(path: &str) -> String {
    if path.is_empty() {
        return ".".to_owned();
    }
    let mut initial = usize::from(path.starts_with('/'));
    if path.starts_with("//") && !path.starts_with("///") {
        initial = 2;
    }
    let mut out: Vec<&str> = Vec::new();
    for comp in path.split('/') {
        if comp.is_empty() || comp == "." {
            continue;
        }
        if comp != ".." || (initial == 0 && out.is_empty()) || out.last() == Some(&"..") {
            out.push(comp);
        } else if !out.is_empty() {
            out.pop();
        }
    }
    let joined = format!("{}{}", "/".repeat(initial), out.join("/"));
    if joined.is_empty() {
        ".".to_owned()
    } else {
        joined
    }
}

/// `Path(p).resolve()` (non-strict): absolute, symbolic links of the existing prefix resolved, `..`
/// applied to what was resolved so far.
pub fn py_resolve(p: &Path) -> PathBuf {
    let abs = if p.is_absolute() {
        p.to_path_buf()
    } else {
        std::env::current_dir().map(|c| c.join(p)).unwrap_or_else(|_| p.to_path_buf())
    };
    let mut cur = PathBuf::new();
    for comp in abs.components() {
        match comp {
            Component::Prefix(_) | Component::RootDir => cur.push(comp.as_os_str()),
            Component::CurDir => {}
            Component::ParentDir => {
                cur.pop();
            }
            Component::Normal(x) => {
                let next = cur.join(x);
                let is_link = fs::symlink_metadata(&next).is_ok_and(|m| m.file_type().is_symlink());
                cur = if is_link { fs::canonicalize(&next).unwrap_or(next) } else { next };
            }
        }
    }
    cur
}

/// `^(.*?)(:\d+(?::\d+)?)$` (Unicode `\d`): (path part, `:line[:col]` suffix).
fn split_line_col(s: &str) -> (&str, &str) {
    let is_d = |c: char| py_decimal(c).is_some();
    let suffix_ok = |t: &str| -> bool {
        let Some(t) = t.strip_prefix(':') else {
            return false;
        };
        let n1 = t.find(|c: char| !is_d(c)).unwrap_or(t.len());
        if n1 == 0 {
            return false;
        }
        let r = &t[n1..];
        if r.is_empty() {
            return true;
        }
        let Some(r) = r.strip_prefix(':') else {
            return false;
        };
        !r.is_empty() && r.chars().all(is_d)
    };
    for (i, c) in s.char_indices() {
        if c == ':' && suffix_ok(&s[i..]) {
            return (&s[..i], &s[i..]);
        }
    }
    (s, "")
}

fn normalize_src(
    raw: &str,
    cur_dir: Option<&Path>,
    root_base: Option<&Path>,
    file: Option<&str>,
    line: usize,
) -> AResult<String> {
    if raw.contains("://") {
        return Ok(raw.to_owned());
    }
    let (before_hash, anchor) = match raw.split_once('#') {
        Some((b, a)) => (b, format!("#{a}")),
        None => (raw, String::new()),
    };
    let (path_part, lc) = split_line_col(before_hash);
    if path_part.is_empty() {
        return Err(AnnotationError::new(file, line, format!("empty path in `src` reference {}", py_repr(raw))));
    }
    let drive = nt_splitroot(path_part).0;
    let norm = if !drive.is_empty() {
        nt_normpath(path_part).replace('\\', "/")
    } else if path_part.starts_with('/') {
        posix_normpath(path_part)
    } else if let (Some(rb), Some(cd)) = (root_base, cur_dir) {
        let target = py_resolve(&py_resolve(cd).join(path_part));
        relpath_display(&target, rb)
    } else {
        path_part.to_owned()
    };
    Ok(format!("{norm}{lc}{anchor}"))
}

fn dedup(items: Vec<String>) -> Vec<String> {
    let mut seen = HashSet::new();
    items.into_iter().filter(|x| seen.insert(x.clone())).collect()
}

fn check_trailing_annotation(raw: &str, file: Option<&str>, line: usize) -> AResult<()> {
    if let Some(i) = raw.find('#') {
        if raw[i..].contains("#:") {
            return Err(AnnotationError::new(
                file,
                line,
                "inline trailing `#:` annotation is not allowed; place `#:` on dedicated line(s) before the declaration",
            ));
        }
    }
    Ok(())
}

/// The fields of one parsed block (`_parse_block`).
struct Block {
    first_line: usize,
    doc_label: Option<String>,
    id: Option<String>,
    values: Option<Vec<(String, String)>>,
    refs: Vec<String>,
    src: Vec<String>,
    ext: Vec<(String, String)>,
}

fn parse_block(
    block: &[(usize, String)],
    cur_dir: Option<&Path>,
    root_base: Option<&Path>,
    file: Option<&str>,
) -> AResult<Block> {
    let mut b = Block {
        first_line: block[0].0,
        doc_label: None,
        id: None,
        values: None,
        refs: Vec::new(),
        src: Vec::new(),
        ext: Vec::new(),
    };
    let mut seen_explicit_label = false;
    for (idx, (ln, body)) in block.iter().enumerate() {
        let ln = *ln;
        if idx == 0 && match_key(body).is_none() {
            b.doc_label = Some(body.clone());
            continue;
        }
        for (key, raw_val) in split_kv_line(body, file, ln)? {
            if RESERVED_KEYS.contains(&key.as_str()) {
                return Err(AnnotationError::new(
                    file,
                    ln,
                    format!(
                        "annotation key {} is reserved for Stage 3 codegen and is unsupported in Stage 1",
                        py_repr(&key)
                    ),
                ));
            }
            match key.as_str() {
                "label" => {
                    if b.doc_label.is_some() || seen_explicit_label {
                        return Err(AnnotationError::new(file, ln, "duplicate `label` in annotation block"));
                    }
                    b.doc_label = Some(single_value(&raw_val, true, "label", file, ln)?);
                    seen_explicit_label = true;
                }
                "id" => {
                    if b.id.is_some() {
                        return Err(AnnotationError::new(file, ln, "duplicate `id` in annotation block"));
                    }
                    let v = single_value(&raw_val, false, "id", file, ln)?;
                    if !is_ident(&v) {
                        return Err(AnnotationError::new(
                            file,
                            ln,
                            format!("invalid annotation `id` {} (expected [A-Za-z_][A-Za-z0-9_]*)", py_repr(&v)),
                        ));
                    }
                    b.id = Some(v);
                }
                "values" => {
                    if b.values.is_some() {
                        return Err(AnnotationError::new(file, ln, "duplicate `values` in annotation block"));
                    }
                    b.values = Some(values_map(&raw_val, file, ln)?);
                }
                "ref" => b.refs.extend(ref_or_src_list(&raw_val, "ref", file, ln)?),
                "src" => {
                    for rs in ref_or_src_list(&raw_val, "src", file, ln)? {
                        b.src.push(normalize_src(&rs, cur_dir, root_base, file, ln)?);
                    }
                }
                k if is_ext_key(k) => {
                    if b.ext.iter().any(|(e, _)| e == k) {
                        return Err(AnnotationError::new(
                            file,
                            ln,
                            format!("duplicate extension key {} in annotation block", py_repr(k)),
                        ));
                    }
                    let v = single_value(&raw_val, true, k, file, ln)?;
                    b.ext.push((key.clone(), v));
                }
                k => {
                    return Err(AnnotationError::new(file, ln, format!("unknown annotation key {}", py_repr(k))));
                }
            }
        }
    }
    b.refs = dedup(std::mem::take(&mut b.refs));
    b.src = dedup(std::mem::take(&mut b.src));
    Ok(b)
}

/// `_validate_block_target`.
#[allow(clippy::too_many_arguments)]
fn validate_block_target(
    block_ln: usize,
    file: Option<&str>,
    target_kind: &str,
    target_name: Option<&str>,
    directive: &str,
    id: Option<&str>,
    values: Option<&[(String, String)]>,
    declared: Option<&[String]>,
    allow_values: bool,
    seen_ids: &HashMap<String, TargetAnnotation>,
    forbidden: &dyn Fn(&str) -> bool,
) -> AResult<()> {
    if let Some(id) = id {
        if !UNNAMED_ID_KINDS.contains(&target_kind) {
            return Err(AnnotationError::new(
                file,
                block_ln,
                format!("annotation `id` is not allowed on named `{directive}` ({target_kind})"),
            ));
        }
        if is_reserved_positional_id(id) {
            return Err(AnnotationError::new(
                file,
                block_ln,
                format!(
                    "annotation `id` {} collides with reserved positional property ID pattern ^(F|E|AE)[0-9]+$",
                    py_repr(id)
                ),
            ));
        }
        if forbidden(id) {
            return Err(AnnotationError::new(
                file,
                block_ln,
                format!("annotation `id` {} collides with a reserved keyword or declared identifier", py_repr(id)),
            ));
        }
        if seen_ids.contains_key(id) {
            return Err(AnnotationError::new(file, block_ln, format!("duplicate annotation `id` {}", py_repr(id))));
        }
    }
    if let Some(values) = values {
        let Some(declared) = declared.filter(|_| allow_values) else {
            return Err(AnnotationError::new(
                file,
                block_ln,
                format!("annotation `values` is not allowed on `{directive}`"),
            ));
        };
        let decl: HashSet<&str> = declared.iter().map(String::as_str).collect();
        let got: HashSet<&str> = values.iter().map(|(k, _)| k.as_str()).collect();
        if decl != got {
            let mut missing: Vec<&str> = decl.difference(&got).copied().collect();
            let mut extra: Vec<&str> = got.difference(&decl).copied().collect();
            missing.sort_unstable();
            extra.sort_unstable();
            let mut parts = Vec::new();
            if !missing.is_empty() {
                parts.push(format!("missing: {}", missing.join(", ")));
            }
            if !extra.is_empty() {
                parts.push(format!("unexpected: {}", extra.join(", ")));
            }
            let tgt = target_name.filter(|t| !t.is_empty()).map(|t| format!(" `{t}`")).unwrap_or_default();
            return Err(AnnotationError::new(
                file,
                block_ln,
                format!(
                    "`values` keys do not match declared values for `{directive}`{tgt} ({})",
                    parts.join("; ")
                ),
            ));
        }
    }
    Ok(())
}

/// The lines of one file as the parser numbers them (a final newline adds no empty line).
fn file_lines(text: &str, file: Option<&str>) -> AResult<Vec<String>> {
    // The spec already parsed, so this cannot fail; an error is still reported, never ignored.
    let mut lines: Vec<String> = split_spec_lines(text, file)
        .map_err(|e| AnnotationError::new(file, 0, e.message))?
        .into_iter()
        .map(|sl| sl.text)
        .collect();
    if text.ends_with('\n') && lines.len() > 1 && lines.last().is_some_and(String::is_empty) {
        lines.pop();
    }
    Ok(lines)
}

fn first_word(s: &str) -> &str {
    s.split(py_isspace).find(|w| !w.is_empty()).unwrap_or("")
}

fn display_path(p: &Path, root_base: Option<&Path>) -> String {
    match root_base {
        Some(rb) => relpath_display(p, rb),
        None => p.display().to_string(),
    }
}

fn read_include(target: &Path, file: Option<&str>, line: usize) -> AResult<String> {
    // Read once already by the include resolution of the parser; failing here is an internal error.
    let bytes = fs::read(target).map_err(|e| AnnotationError::new(file, line, format!("cannot read include: {e}")))?;
    String::from_utf8(bytes).map_err(|_| AnnotationError::new(file, line, "cannot read include: not UTF-8 text"))
}

struct IncludeState {
    root_base: Option<PathBuf>,
    active: Vec<PathBuf>,
    seen_done: HashSet<PathBuf>,
    /// Nesting of the `include` being walked (0: the root file).
    depth: usize,
}

/// How deep `include`s may nest while annotations are read. The Python reader recursed once per level and
/// ended in `RecursionError` from 981 levels on (measured with xiryu-forge/delegate.py at 9a4743a and its default recursion
/// limit of 1000); the walk here fails the same way there, so its stack use is bounded too.
pub const MAX_INCLUDE_DEPTH: usize = 980;

/// An `include` the walk enters next: the resolved target, its text and how it is shown.
struct IncludeReq {
    target: PathBuf,
    text: String,
    disp: String,
    parent: Option<PathBuf>,
}

impl IncludeState {
    fn new(base_dir: Option<&Path>, source_name: Option<&str>) -> Self {
        let root_base = base_dir.map(py_resolve);
        let mut active = Vec::new();
        if let (Some(rb), Some(src)) = (&root_base, source_name) {
            active.push(py_resolve(&rb.join(src)));
        }
        Self {
            root_base,
            active,
            seen_done: HashSet::new(),
            depth: 0,
        }
    }

    fn enter(&mut self, req: &IncludeReq) -> AResult<()> {
        if self.depth >= MAX_INCLUDE_DEPTH {
            return Err(AnnotationError::recursion_limit());
        }
        self.depth += 1;
        self.active.push(req.target.clone());
        Ok(())
    }

    fn leave(&mut self, target: PathBuf, res: AResult<()>) -> AResult<()> {
        self.depth -= 1;
        self.active.pop();
        res?;
        self.seen_done.insert(target);
        Ok(())
    }
}

// ------------------------------------------------------------------ `.xry`

/// The annotations of an `.xry` spec (`annotation_reader.read_xry_annotations`). `spec` is the spec
/// parsed from the same `text`, `base_dir` and `source_name` (the Python reader parses it again).
pub fn read_xry_annotations(
    text: &str,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
    spec: &Spec,
) -> AResult<SpecAnnotations> {
    let mut inc = IncludeState::new(base_dir, source_name);
    let enum_vals: HashMap<&str, Vec<String>> = spec
        .decls
        .iter()
        .filter(|d| d.kind == DeclKind::Enum)
        .map(|d| (d.name.as_str(), d.values.iter().map(val_str).collect()))
        .collect();
    let mut forbidden: HashSet<String> = XRY_RESERVED.iter().chain(XRY_DIRECTIVE_WORDS).map(|s| (*s).to_owned()).collect();
    forbidden.extend(spec.decls.iter().map(|d| d.name.clone()));
    forbidden.extend(spec.actions.iter().map(|a| a.name.clone()));
    forbidden.extend(spec.maps.iter().map(|m| m.name.clone()));
    forbidden.extend(spec.action_origins.values().map(|o| o.template.clone()));
    // Issue #119: what an annotated `map` / `set` line or indexed-action template stands for is read from
    // the parser's tables by source location, never by parsing the declaration again.
    let maps_at: HashMap<(Option<&str>, usize), &crate::cnf::MapInfo> =
        spec.maps.iter().map(|m| ((m.file.as_deref(), m.line_no), m)).collect();
    let mut templates_at: TemplatesAt<'_> = HashMap::new();
    for (inst, o) in &spec.action_origins {
        templates_at
            .entry((o.file.as_deref(), o.line_no))
            .or_insert_with(|| (o.template.as_str(), Vec::new()))
            .1
            .push(inst.as_str());
    }
    let mut out = SpecAnnotations::default();
    let mut counters: HashMap<&'static str, usize> = HashMap::new();
    let ctx = XryCtx {
        enum_vals: &enum_vals,
        forbidden: &forbidden,
        maps_at: &maps_at,
        templates_at: &templates_at,
    };
    let root_dir = inc.root_base.clone();
    xry_walk(text, root_dir.as_deref(), source_name, &ctx, &mut inc, &mut counters, &mut out)?;
    validate_meta_origin(&out)?;
    Ok(out)
}

fn validate_meta_origin(out: &SpecAnnotations) -> AResult<()> {
    use crate::meta_origin_impl::DefaultMetaOriginPolicy;
    use crate::meta_origin_spec::{MetaOriginError, MetaOriginPolicy};

    DefaultMetaOriginPolicy.extract_spec_origin(out).map(|_| ()).map_err(|err| {
        let (file, line) = match &err {
            MetaOriginError::InvalidRole { file, line, .. }
            | MetaOriginError::InvalidGroup { file, line, .. }
            | MetaOriginError::InvalidFrontendOrigin { file, line, .. }
            | MetaOriginError::DuplicateKey { file, line, .. } => (file.as_deref(), *line),
        };
        let full = err.to_string();
        let loc_prefix = match file.filter(|s| !s.is_empty()) {
            Some(f) => format!("{f}:{line}: "),
            None => format!("line {line}: "),
        };
        let msg = full.strip_prefix(&loc_prefix).unwrap_or(&full).to_owned();
        AnnotationError::new(file, line, msg)
    })
}

fn val_str(v: &Val) -> String {
    match v {
        Val::Bool(b) => if *b { "True" } else { "False" }.to_owned(),
        Val::Enum(s) => s.clone(),
        Val::Int(n) => n.to_string(),
    }
}

/// (file, line) of an indexed-action template -> (template name, its instances).
type TemplatesAt<'a> = HashMap<(Option<&'a str>, usize), (&'a str, Vec<&'a str>)>;

struct XryCtx<'a> {
    enum_vals: &'a HashMap<&'a str, Vec<String>>,
    forbidden: &'a HashSet<String>,
    maps_at: &'a HashMap<(Option<&'a str>, usize), &'a crate::cnf::MapInfo>,
    templates_at: &'a TemplatesAt<'a>,
}

fn xry_walk(
    text: &str,
    cur_dir: Option<&Path>,
    cur_file: Option<&str>,
    ctx: &XryCtx<'_>,
    inc: &mut IncludeState,
    counters: &mut HashMap<&'static str, usize>,
    out: &mut SpecAnnotations,
) -> AResult<()> {
    let mut pending: Vec<(usize, String)> = Vec::new();
    for (i, raw) in file_lines(text, cur_file)?.iter().enumerate() {
        let Some(req) = xry_line(i + 1, raw, cur_dir, cur_file, ctx, inc, counters, out, &mut pending)? else {
            continue;
        };
        inc.enter(&req)?;
        let res = xry_walk(&req.text, req.parent.as_deref(), Some(&req.disp), ctx, inc, counters, out);
        inc.leave(req.target, res)?;
    }
    if let Some(&(first, _)) = pending.first() {
        return Err(AnnotationError::new(cur_file, first, "orphan `#:` annotation block at end of file"));
    }
    Ok(())
}

/// One line of an `.xry` file for [`xry_walk`]: an `include` to enter next, or `None`. Kept out of the
/// walk's frame (`inline(never)`), so a nested `include` holds only the walk's small frame.
#[inline(never)]
#[allow(clippy::too_many_arguments)]
fn xry_line(
    line_no: usize,
    raw: &str,
    cur_dir: Option<&Path>,
    cur_file: Option<&str>,
    ctx: &XryCtx<'_>,
    inc: &mut IncludeState,
    counters: &mut HashMap<&'static str, usize>,
    out: &mut SpecAnnotations,
    pending: &mut Vec<(usize, String)>,
) -> AResult<Option<IncludeReq>> {
        let stripped = raw.trim_start_matches(py_isspace);
        if let Some(body) = stripped.strip_prefix("#:") {
            let body = py_strip(body);
            if body.is_empty() {
                return Err(AnnotationError::new(cur_file, line_no, "empty `#:` annotation line"));
            }
            pending.push((line_no, body.to_owned()));
            return Ok(None);
        }
        if stripped.starts_with('#') {
            return Ok(None);
        }
        if stripped.is_empty() {
            if let Some(&(first, _)) = pending.first() {
                return Err(AnnotationError::new(
                    cur_file,
                    first,
                    "orphan `#:` annotation block (followed by blank line)",
                ));
            }
            return Ok(None);
        }
        check_trailing_annotation(raw, cur_file, line_no)?;
        let code = py_strip(strip_line_comment(raw));
        let head = first_word(code);
        if head == "include" {
            if let Some(&(first, _)) = pending.first() {
                return Err(AnnotationError::new(
                    cur_file,
                    first,
                    "orphan `#:` annotation block (`include` cannot be annotated)",
                ));
            }
            let arg = py_strip(&code[7..]);
            let Some(cd) = cur_dir else {
                return Err(AnnotationError::new(cur_file, line_no, "`include` requires a file-backed spec"));
            };
            let target = py_resolve(&cd.join(arg));
            if inc.active.contains(&target) || inc.seen_done.contains(&target) {
                return Ok(None);
            }
            let text = read_include(&target, cur_file, line_no)?;
            let disp = display_path(&target, inc.root_base.as_deref());
            let parent = target.parent().map(Path::to_path_buf);
            return Ok(Some(IncludeReq { target, text, disp, parent }));
        }
        let Some(target_kind) = xry_annotatable(head) else {
            if let Some(&(first, _)) = pending.first() {
                return Err(AnnotationError::new(
                    cur_file,
                    first,
                    format!("orphan `#:` annotation block (`{head}` cannot be annotated)"),
                ));
            }
            return Ok(None);
        };
        let after = py_strip(&code[head.len()..]);
        let mut target_name: Option<String> = None;
        let mut prop: Option<(&'static str, usize)> = None;
        let loc = (cur_file, line_no);
        match head {
            "var" | "int" => target_name = Some(first_word(after).to_owned()),
            "enum" => target_name = Some(py_strip(after.split_once('=').map_or(after, |(l, _)| l)).to_owned()),
            "map" | "set" | "rel" => {
                let Some(mi) = ctx.maps_at.get(&loc) else {
                    // Fail closed: a map line the parser's table does not know.
                    return Err(AnnotationError::new(
                        cur_file,
                        line_no,
                        format!("internal error: no `{head}` declared at this line"),
                    ));
                };
                target_name = Some(mi.name.clone());
            }
            "action" => {
                target_name = Some(match ctx.templates_at.get(&loc) {
                    // `a(k in m)`: the template name from the origin table.
                    Some((template, _)) => (*template).to_owned(),
                    None => py_strip(after.split_once(':').map_or(after, |(l, _)| l)).to_owned(),
                });
            }
            "forbid" | "invariant" | "eventually" | "always_eventually" => {
                let group = match head {
                    "forbid" | "invariant" => "forbid",
                    "eventually" => "eventually",
                    _ => "always_eventually",
                };
                let c = counters.entry(group).or_insert(0);
                prop = Some((group, *c));
                *c += 1;
            }
            _ => {}
        }
        if pending.is_empty() {
            return Ok(None);
        }
        let b = parse_block(&pending, cur_dir, inc.root_base.as_deref(), cur_file)?;
        pending.clear();
        let declared = if head == "enum" {
            target_name.as_deref().filter(|t| !t.is_empty()).and_then(|t| ctx.enum_vals.get(t)).map(Vec::as_slice)
        } else {
            None
        };
        validate_block_target(
            b.first_line,
            cur_file,
            target_kind,
            target_name.as_deref(),
            head,
            b.id.as_deref(),
            b.values.as_deref(),
            declared,
            head == "enum",
            &out.by_id,
            &|id| ctx.forbidden.contains(id),
        )?;
        let ann = TargetAnnotation {
            target_kind: target_kind.to_owned(),
            target_name: target_name.clone(),
            directive: head.to_owned(),
            prop_group: prop.map(|(g, _)| g.to_owned()),
            prop_index: prop.map(|(_, i)| i),
            file: cur_file.map(str::to_owned),
            line: line_no,
            doc_label: b.doc_label,
            id: b.id.clone(),
            values: b.values,
            refs: b.refs,
            src: b.src,
            ext: b.ext,
        };
        out.by_loc.insert((cur_file.map(str::to_owned), line_no), ann.clone());
        if matches!(head, "map" | "set" | "rel") {
            // Issue #119: every cell (internal name) inherits the map's block; the map name itself is not
            // a variable of the expanded spec.
            for cell in &ctx.maps_at[&loc].cells {
                out.by_var.insert(cell.clone(), TargetAnnotation { target_name: Some(cell.clone()), ..ann.clone() });
            }
        } else if let Some((_, insts)) = ctx.templates_at.get(&loc).filter(|_| head == "action") {
            // Issue #119: every instance of an indexed action inherits the template's block.
            for inst in insts {
                out.by_action
                    .insert((*inst).to_owned(), TargetAnnotation { target_name: Some((*inst).to_owned()), ..ann.clone() });
            }
        } else if let Some(t) = &target_name {
            match target_kind {
                "var" => {
                    out.by_var.insert(t.clone(), ann.clone());
                }
                "action" => {
                    out.by_action.insert(t.clone(), ann.clone());
                }
                _ => {}
            }
        }
        if let Some((g, i)) = prop {
            out.by_property.insert((g.to_owned(), i), ann.clone());
        }
        if let Some(id) = b.id {
            out.by_id.insert(id, ann);
        }
        Ok(None)
}


// ------------------------------------------------------------------ declarative `.dsl`

/// Why `.dsl` annotations could not be read: the spec itself (as the declarative parser reports it) or
/// an annotation.
#[derive(Debug, Clone)]
pub enum DslAnnotationError {
    Spec(DeclError),
    Annotation(AnnotationError),
}

impl From<AnnotationError> for DslAnnotationError {
    fn from(e: AnnotationError) -> Self {
        Self::Annotation(e)
    }
}

struct DslEntry {
    target_kind: String,
    target_name: Option<String>,
    var_names: Vec<String>,
    directive: String,
    prop_group: Option<String>,
    raw_prop_pos: Option<usize>,
    file: Option<String>,
    line: usize,
    allow_values: bool,
    block: Block,
}

struct DslWalk<'a> {
    schema: &'a DeclarativeSchema,
    include_kw: &'a str,
    inc: IncludeState,
    entries: Vec<DslEntry>,
    raw_counts: HashMap<String, usize>,
    /// (group, index of the entry in `entries` if annotated), in encounter order.
    macro_props: Vec<(String, Option<usize>, PropertyLine)>,
    /// Properties written without a macro, with their position in the group.
    raw_props: Vec<(String, usize, PropertyLine)>,
    extra_forbidden: HashSet<String>,
}

/// The annotations of a declarative `.dsl` spec.
pub fn read_dsl_annotations(
    text: &str,
    schema: &DeclarativeSchema,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
) -> Result<SpecAnnotations, DslAnnotationError> {
    let opts = ParseOptions {
        base_dir,
        source_name,
        disabled_macros: HashSet::new(),
        expr_macro_overrides: HashMap::new(),
        disabled_effect_macros: HashSet::new(),
        disabled_step_macros: HashSet::new(),
        neutralized_step_macros: HashSet::new(),
        needs_steps: false,
    };
    let dspec = parse_declarative_spec(schema, text, &opts).map_err(DslAnnotationError::Spec)?;
    let include_kw = schema.keywords.get("include").map_or("include", String::as_str);
    let mut w = DslWalk {
        schema,
        include_kw,
        inc: IncludeState::new(base_dir, source_name),
        entries: Vec::new(),
        raw_counts: HashMap::new(),
        macro_props: Vec::new(),
        raw_props: Vec::new(),
        extra_forbidden: HashSet::new(),
    };
    let root_dir = w.inc.root_base.clone();
    dsl_walk(&mut w, text, root_dir.as_deref(), source_name)?;

    let enum_vals: HashMap<&str, Vec<String>> = dspec
        .decls
        .iter()
        .filter(|d| !d.is_internal && matches!(d.kind, VarKind::State | VarKind::Enum))
        .map(|d| {
            let vals = match &d.values {
                VarValues::Strings(v) => v.clone(),
                VarValues::Ints(v) => v.iter().map(i64::to_string).collect(),
                VarValues::Empty => Vec::new(),
            };
            (d.domain_name.as_str(), vals)
        })
        .collect();
    let mut forbidden: HashSet<String> = w.extra_forbidden.clone();
    forbidden.extend(schema.keywords.values().cloned());
    forbidden.insert("invariant".to_owned());
    forbidden.extend(dspec.decls.iter().filter(|d| !d.is_internal).map(|d| d.domain_name.clone()));
    forbidden.extend(dspec.states.iter().cloned());
    forbidden.extend(dspec.roles.iter().cloned());
    forbidden.extend(dspec.users.iter().map(|(u, _)| u.clone()));
    forbidden.extend(dspec.records.iter().cloned());
    forbidden.extend(schema.properties.keys().cloned());
    forbidden.extend(schema.expr_macros.keys().cloned());
    forbidden.extend(schema.effect_macros.keys().cloned());
    let is_forbidden =
        |id: &str| forbidden.contains(id) || RENAMEABLE_KEYWORDS_ORDER.contains(&id) || is_non_renameable_keyword(id);

    let defaults_offset = if matches!(dspec.mode.as_str(), "bmc" | "induction") {
        schema.defaults_forbids.len()
    } else {
        0
    };
    let raw_count = |g: &str| w.raw_counts.get(g).copied().unwrap_or(0);
    let mut cursor: HashMap<&str, usize> = HashMap::from([
        ("forbid", defaults_offset + raw_count("forbid")),
        ("eventually", raw_count("eventually")),
        ("always_eventually", raw_count("always_eventually")),
    ]);
    let mut macro_index: HashMap<usize, usize> = HashMap::new();
    let mut property_lines: HashMap<(String, usize), PropertyLine> = HashMap::new();
    for (g, pos, at) in &w.raw_props {
        property_lines.insert((g.clone(), pos + if g == "forbid" { defaults_offset } else { 0 }), at.clone());
    }
    for (g, entry, at) in &w.macro_props {
        let c = cursor.get_mut(g.as_str()).expect("property group");
        if let Some(e) = entry {
            macro_index.insert(*e, *c);
        }
        property_lines.insert((g.clone(), *c), at.clone());
        *c += 1;
    }

    let mut out = SpecAnnotations { property_lines, ..Default::default() };
    for (ei, e) in w.entries.iter().enumerate() {
        let prop_index = e.prop_group.as_deref().map(|g| match e.raw_prop_pos {
            Some(p) => (if g == "forbid" { defaults_offset } else { 0 }) + p,
            None => macro_index[&ei],
        });
        let lookup = e.allow_values.then(|| e.target_name.clone().unwrap_or_else(|| "state".to_owned()));
        let declared = lookup.as_deref().and_then(|l| enum_vals.get(l)).map(Vec::as_slice);
        validate_block_target(
            e.block.first_line,
            e.file.as_deref(),
            &e.target_kind,
            e.target_name.as_deref(),
            &e.directive,
            e.block.id.as_deref(),
            e.block.values.as_deref(),
            declared,
            e.allow_values,
            &out.by_id,
            &is_forbidden,
        )?;
        let ann = TargetAnnotation {
            target_kind: e.target_kind.clone(),
            target_name: e.target_name.clone(),
            directive: e.directive.clone(),
            prop_group: e.prop_group.clone(),
            prop_index,
            file: e.file.clone(),
            line: e.line,
            doc_label: e.block.doc_label.clone(),
            id: e.block.id.clone(),
            values: e.block.values.clone(),
            refs: e.block.refs.clone(),
            src: e.block.src.clone(),
            ext: e.block.ext.clone(),
        };
        out.by_loc.insert((e.file.clone(), e.line), ann.clone());
        if e.target_kind == "var" || e.target_kind == "container" {
            for vn in &e.var_names {
                out.by_var.insert(
                    vn.clone(),
                    TargetAnnotation {
                        target_name: Some(vn.clone()),
                        prop_group: None,
                        prop_index: None,
                        ..ann.clone()
                    },
                );
            }
        } else if e.target_kind == "action" {
            if !e.var_names.is_empty() {
                for an in &e.var_names {
                    out.by_action.insert(
                        an.clone(),
                        TargetAnnotation {
                            target_name: Some(an.clone()),
                            prop_group: None,
                            prop_index: None,
                            ..ann.clone()
                        },
                    );
                }
            } else if let Some(t) = &e.target_name {
                out.by_action.insert(t.clone(), ann.clone());
            }
        }
        if let (Some(g), Some(i)) = (&e.prop_group, prop_index) {
            out.by_property.insert((g.clone(), i), ann.clone());
        }
        if let Some(id) = &e.block.id {
            out.by_id.insert(id.clone(), ann);
        }
    }
    validate_meta_origin(&out)?;
    Ok(out)
}

/// `^[A-Za-z_][A-Za-z0-9_]*` at the start of `s`.
fn ident_prefix(s: &str) -> Option<&str> {
    let mut it = s.char_indices();
    let (_, c0) = it.next()?;
    if !(c0.is_ascii_alphabetic() || c0 == '_') {
        return None;
    }
    let end = it.find(|&(_, c)| !(c.is_ascii_alphanumeric() || c == '_')).map_or(s.len(), |(i, _)| i);
    Some(&s[..end])
}

fn dsl_walk(w: &mut DslWalk<'_>, text: &str, cur_dir: Option<&Path>, cur_file: Option<&str>) -> AResult<()> {
    let mut pending: Vec<(usize, String)> = Vec::new();
    let mut block_depth: isize = 0;
    for (i, raw) in file_lines(text, cur_file)?.iter().enumerate() {
        let Some(req) = dsl_line(w, i + 1, raw, cur_dir, cur_file, &mut pending, &mut block_depth)? else {
            continue;
        };
        w.inc.enter(&req)?;
        let res = dsl_walk(w, &req.text, req.parent.as_deref(), Some(&req.disp));
        w.inc.leave(req.target, res)?;
    }
    if let Some(&(first, _)) = pending.first() {
        return Err(AnnotationError::new(cur_file, first, "orphan `#:` annotation block at end of file"));
    }
    Ok(())
}

/// One line of a `.dsl` file for [`dsl_walk`] (see [`xry_line`]).
#[inline(never)]
fn dsl_line(
    w: &mut DslWalk<'_>,
    line_no: usize,
    raw: &str,
    cur_dir: Option<&Path>,
    cur_file: Option<&str>,
    pending: &mut Vec<(usize, String)>,
    block_depth: &mut isize,
) -> AResult<Option<IncludeReq>> {
        let stripped = raw.trim_start_matches(py_isspace);
        if let Some(body) = stripped.strip_prefix("#:") {
            if *block_depth > 0 {
                return Err(AnnotationError::new(
                    cur_file,
                    line_no,
                    "`#:` annotation is not allowed inside a `pool` block",
                ));
            }
            let body = py_strip(body);
            if body.is_empty() {
                return Err(AnnotationError::new(cur_file, line_no, "empty `#:` annotation line"));
            }
            pending.push((line_no, body.to_owned()));
            return Ok(None);
        }
        if stripped.starts_with('#') {
            return Ok(None);
        }
        if stripped.is_empty() {
            if *block_depth == 0 {
                if let Some(&(first, _)) = pending.first() {
                    return Err(AnnotationError::new(
                        cur_file,
                        first,
                        "orphan `#:` annotation block (followed by blank line)",
                    ));
                }
            }
            return Ok(None);
        }
        check_trailing_annotation(raw, cur_file, line_no)?;
        let code = py_strip(strip_line_comment(raw));
        if *block_depth > 0 {
            let opens = code.matches('{').count() as isize;
            let closes = code.matches('}').count() as isize;
            *block_depth = (*block_depth + opens - closes).max(0);
            return Ok(None);
        }
        let head = first_word(code);
        let rest = py_strip(&code[head.len()..]);
        if head == w.include_kw {
            if let Some(&(first, _)) = pending.first() {
                return Err(AnnotationError::new(
                    cur_file,
                    first,
                    format!("orphan `#:` annotation block (`{head}` cannot be annotated)"),
                ));
            }
            let Some(cd) = cur_dir else {
                return Err(AnnotationError::new(cur_file, line_no, format!("`{head}` requires a file-backed spec")));
            };
            let target = py_resolve(&cd.join(rest));
            if w.inc.active.contains(&target) || w.inc.seen_done.contains(&target) {
                return Ok(None);
            }
            let text = read_include(&target, cur_file, line_no)?;
            let disp = display_path(&target, w.inc.root_base.as_deref());
            let parent = target.parent().map(Path::to_path_buf);
            return Ok(Some(IncludeReq { target, text, disp, parent }));
        }
        let canon = w.schema.surface_to_canonical.get(head).map(String::as_str);
        if canon.is_none() {
            if let Some(m) = w.schema.properties.get(head) {
                let (target_kind, group) = match m.kind.as_str() {
                    g @ ("forbid" | "eventually" | "always_eventually") => ("property".to_owned(), Some(g.to_owned())),
                    other => (other.to_owned(), None),
                };
                let mut entry_idx = None;
                if !pending.is_empty() {
                    let block = parse_block(&pending, cur_dir, w.inc.root_base.as_deref(), cur_file)?;
                    pending.clear();
                    w.entries.push(DslEntry {
                        target_kind,
                        target_name: None,
                        var_names: Vec::new(),
                        directive: format!("macro:{head}"),
                        prop_group: group.clone(),
                        raw_prop_pos: None,
                        file: cur_file.map(str::to_owned),
                        line: line_no,
                        allow_values: false,
                        block,
                    });
                    entry_idx = Some(w.entries.len() - 1);
                }
                if let Some(g) = group {
                    let at = PropertyLine { file: cur_file.map(str::to_owned), line: line_no, text: code.to_owned() };
                    w.macro_props.push((g, entry_idx, at));
                }
                return Ok(None);
            }
        }
        if canon == Some("action")
            && rest
                .strip_prefix("first_match")
                .is_some_and(|r| r.starts_with(py_isspace) || r.starts_with('{'))
        {
            if let Some(&(first, _)) = pending.first() {
                return Err(AnnotationError::new(
                    cur_file,
                    first,
                    "orphan `#:` annotation block (`action first_match` block cannot be annotated)",
                ));
            }
            let opens = code.matches('{').count() as isize;
            let closes = code.matches('}').count() as isize;
            if opens > closes {
                *block_depth = opens - closes;
            }
            return Ok(None);
        }
        if matches!(canon, Some("pool" | "struct" | "map" | "type" | "sequence")) {
            let opens = code.matches('{').count() as isize;
            let closes = code.matches('}').count() as isize;
            if opens > closes {
                *block_depth = opens - closes;
            }
        }
        let Some(target_kind) = canon.and_then(dsl_annotatable) else {
            if let Some(&(first, _)) = pending.first() {
                return Err(AnnotationError::new(
                    cur_file,
                    first,
                    format!("orphan `#:` annotation block (`{head}` cannot be annotated)"),
                ));
            }
            return Ok(None);
        };
        let canon = canon.unwrap_or_default();
        let mut target_name: Option<String> = None;
        let mut var_names: Vec<String> = Vec::new();
        let mut allow_values = false;
        let mut prop_group: Option<String> = None;
        let mut raw_pos: Option<usize> = None;
        match canon {
            "states" => {
                target_name = Some("state".to_owned());
                var_names = vec!["state".to_owned()];
                allow_values = true;
            }
            "flags" | "records" => {
                var_names = rest.split(',').map(py_strip).filter(|x| !x.is_empty()).map(str::to_owned).collect();
            }
            "var" => {
                target_name = Some(rest.to_owned());
                var_names = vec![rest.to_owned()];
            }
            "counter" | "int" => {
                let t = first_word(rest).to_owned();
                var_names = vec![t.clone()];
                target_name = Some(t);
            }
            "enum" => {
                let t = py_strip(rest.split_once('=').map_or(rest, |(l, _)| l)).to_owned();
                var_names = vec![t.clone()];
                target_name = Some(t);
                allow_values = true;
            }
            "user" => target_name = Some(py_strip(rest.split_once(':').map_or(rest, |(l, _)| l)).to_owned()),
            "pool" => {
                let t = first_word(rest.split_once('{').map_or(rest, |(l, _)| l)).to_owned();
                w.extra_forbidden.insert(t.clone());
                var_names = vec![t.clone()];
                target_name = Some(t);
            }
            "struct" => {
                let t = first_word(
                    rest.split_once('{')
                        .map_or_else(|| rest.split_once(':').map_or(rest, |(l, _)| l), |(l, _)| l),
                )
                .to_owned();
                w.extra_forbidden.insert(t.clone());
                var_names = vec![t.clone()];
                target_name = Some(t);
            }
            "map" | "rel" | "set" => {
                let t = first_word(rest.split_once(':').map_or(rest, |(l, _)| l)).to_owned();
                w.extra_forbidden.insert(t.clone());
                var_names = vec![t.clone()];
                target_name = Some(t);
            }
            "queue" | "bag" => {
                let t = first_word(rest).to_owned();
                w.extra_forbidden.insert(t.clone());
                var_names = vec![t.clone()];
                target_name = Some(t);
            }
            "transition" | "action" => {
                let lhs = py_strip(rest.split_once(':').map_or(rest, |(l, _)| l));
                if canon == "action" && lhs.contains(',') && !lhs.contains('(') {
                    let names: Vec<String> = lhs
                        .split(',')
                        .filter_map(|p| ident_prefix(py_strip(p)).map(str::to_owned))
                        .collect();
                    for name in &names {
                        w.extra_forbidden.insert(name.clone());
                    }
                    target_name = names.first().cloned();
                    var_names = names;
                } else if let Some(name) = ident_prefix(lhs) {
                    w.extra_forbidden.insert(name.to_owned());
                    target_name = Some(name.to_owned());
                }
            }
            "forbid" | "eventually" | "always_eventually" => {
                let c = w.raw_counts.entry(canon.to_owned()).or_insert(0);
                raw_pos = Some(*c);
                let at = PropertyLine { file: cur_file.map(str::to_owned), line: line_no, text: rest.to_owned() };
                w.raw_props.push((canon.to_owned(), *c, at));
                *c += 1;
                prop_group = Some(canon.to_owned());
            }
            _ => {}
        }
        if pending.is_empty() {
            return Ok(None);
        }
        let block = parse_block(&pending, cur_dir, w.inc.root_base.as_deref(), cur_file)?;
        pending.clear();
        w.entries.push(DslEntry {
            target_kind: target_kind.to_owned(),
            target_name,
            var_names,
            directive: canon.to_owned(),
            prop_group,
            raw_prop_pos: raw_pos,
            file: cur_file.map(str::to_owned),
            line: line_no,
            allow_values,
            block,
        });
        Ok(None)
}


#[cfg(test)]
mod tests {
    //! Mirrors tests/test_annotations.py (the `.xry` cases also run end to end through `xiryu trace check`
    //! in the `trace` golden corpus, which pins their messages).
    use super::*;
    use crate::xry_parser::{parse_xry_resolved, XryLine};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use xiryu_decl_ir::expr::resolve_includes;
    use xiryu_decl_ir::schema::load_declarative_schema_from_source;

    struct TmpDir(PathBuf);
    impl TmpDir {
        fn new() -> Self {
            static SEQ: AtomicUsize = AtomicUsize::new(0);
            let p = std::env::temp_dir().join(format!(
                "xiryu-ann-{}-{}",
                std::process::id(),
                SEQ.fetch_add(1, Ordering::SeqCst)
            ));
            fs::create_dir_all(&p).unwrap();
            Self(fs::canonicalize(&p).unwrap())
        }
        fn write(&self, rel: &str, text: &str) {
            let p = self.0.join(rel);
            fs::create_dir_all(p.parent().unwrap()).unwrap();
            fs::write(p, text).unwrap();
        }
    }
    impl Drop for TmpDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn parse(text: &str, base: Option<&Path>, name: Option<&str>) -> Spec {
        let lines = resolve_includes(text, "include", true, base, name).expect("spec resolves");
        let xl: Vec<XryLine<'_>> = lines
            .iter()
            .map(|l| XryLine { text: &l.text, file: l.file.as_deref(), line_no: l.line_no })
            .collect();
        parse_xry_resolved(&xl).expect("spec parses")
    }

    fn read(text: &str, base: Option<&Path>, name: Option<&str>) -> AResult<SpecAnnotations> {
        read_xry_annotations(text, base, name, &parse(text, base, name))
    }

    /// `include`s nest at most [`MAX_INCLUDE_DEPTH`] levels, as deep as the Python reader went before its
    /// `RecursionError`; the walk keeps only a small frame per level. On an 8 MiB thread (the product's main
    /// thread), whatever stack the test harness gives its threads.
    #[test]
    fn include_depth_is_bounded() {
        std::thread::Builder::new()
            .stack_size(8 << 20)
            .spawn(|| {
                for (n, ok) in [(MAX_INCLUDE_DEPTH, true), (MAX_INCLUDE_DEPTH + 1, false)] {
                    let t = TmpDir::new();
                    for i in 0..n {
                        t.write(&format!("f{i}.xry"), &if i + 1 < n { format!("include f{}.xry\n", i + 1) } else { "var y\n".into() });
                    }
                    let main = "mode bmc\nsteps 1\nvar x\ninclude f0.xry\n#: id: P1\nforbid x\n";
                    let res = read(main, Some(&t.0), Some("main.xry"));
                    match (ok, res) {
                        (true, Ok(a)) => assert!(a.by_id.contains_key("P1")),
                        (false, Err(e)) => assert!(e.recursion_limit, "{e:?}"),
                        (_, other) => panic!("{n} levels: {other:?}"),
                    }
                }
            })
            .unwrap()
            .join()
            .unwrap();
    }

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| (*x).to_owned()).collect()
    }

    fn kv(v: &[(&str, &str)]) -> Vec<(String, String)> {
        v.iter().map(|(a, b)| ((*a).to_owned(), (*b).to_owned())).collect()
    }

    #[test]
    fn all_xry_directives_keys_and_indexing() {
        let spec = r#"# Note: #: is doc syntax
mode ltl
steps 4

#: Service lifecycle phase
#: values: idle=waiting, busy="processing # req", done=completed
#: ref: DOC-1, "DOC-2, A"
#: src: https://example.com/spec#sec-1
enum st = idle | busy | done

#: label: "Quota \"remaining\" # slot"
#: ref: SYS-10
#: src: design.md:10:2#quota
#: x.audit.owner: platform_team
int quota 0..2

#: Alert active boolean flag
var alert

#: Initial state setup
#: id: init_idle
init st == idle and quota == 1 and not alert

#: Always enforce non-negative quota # trailing normal comment
#: id: req_quota_nonneg
rule quota >= 0

#: Secondary assumption
#: id: asm_alert
assume not (st == idle and alert)

#: Global step relation
#: id: trans_step
trans next.quota <= 2

#: Advance to busy phase
#: ref: ACT-1   src: impl.py:25
action go_busy: st == idle => next.st == busy and next.quota == quota and next.alert == alert

#: Finish cleanly
action finish: st == busy => next.st == done and next.alert

#: Wait idly
action wait_done: st == done => true

#: Goal is eventually done
#: id: live_done
#: ref: LIV-1
eventually st == done

#: Busy implies eventual finish
#: id: req_busy_finishes
always_eventually st == busy -> st == done

#: Make sure go_busy happens often
#: id: fair_go
fair go_busy

#: Weak fairness on finish
#: id: wf_finish
weak_fair finish

#: Strong fairness expression
#: id: sf_wait
strong_fair st == done -> st == done
"#;
        let ann = read(spec, None, Some("main.xry")).unwrap();
        let st = &ann.by_var["st"];
        assert_eq!(st.target_kind, "var");
        assert_eq!(st.doc_label.as_deref(), Some("Service lifecycle phase"));
        assert_eq!(
            st.values.as_deref(),
            Some(&kv(&[("idle", "waiting"), ("busy", "processing # req"), ("done", "completed")])[..])
        );
        assert_eq!(st.refs, s(&["DOC-1", "DOC-2, A"]));
        assert_eq!(st.src, s(&["https://example.com/spec#sec-1"]));
        let quota = &ann.by_var["quota"];
        assert_eq!(quota.doc_label.as_deref(), Some("Quota \"remaining\" # slot"));
        assert_eq!(quota.src, s(&["design.md:10:2#quota"]));
        assert_eq!(quota.ext, kv(&[("x.audit.owner", "platform_team")]));
        assert_eq!(ann.by_var["alert"].doc_label.as_deref(), Some("Alert active boolean flag"));
        assert_eq!(ann.by_action["go_busy"].target_kind, "action");
        assert_eq!(ann.by_action["go_busy"].refs, s(&["ACT-1"]));
        assert_eq!(ann.by_action["go_busy"].src, s(&["impl.py:25"]));
        assert_eq!(ann.by_id["init_idle"].target_kind, "init");
        for (id, directive) in [
            ("req_quota_nonneg", "rule"),
            ("asm_alert", "assume"),
            ("trans_step", "trans"),
            ("fair_go", "fair"),
            ("wf_finish", "weak_fair"),
            ("sf_wait", "strong_fair"),
        ] {
            assert_eq!(ann.by_id[id].directive, directive);
        }
        let ev = &ann.by_property[&("eventually".to_owned(), 0)];
        assert_eq!(ev.id.as_deref(), Some("live_done"));
        assert_eq!(ev.prop_index, Some(0));
        assert_eq!(
            ann.by_property[&("always_eventually".to_owned(), 0)].id.as_deref(),
            Some("req_busy_finishes")
        );
        let ev_line = spec.lines().position(|l| l == "eventually st == done").unwrap() + 1;
        assert_eq!(ann.by_loc[&(Some("main.xry".to_owned()), ev_line)].id.as_deref(), Some("live_done"));
    }

    #[test]
    fn safety_property_indexing_with_diamond_includes() {
        let t = TmpDir::new();
        t.write("inc/shared.xry", "#: Shared status flag\nvar ok\n\n#: Shared safety check\n#: id: p_shared\ninvariant ok\n");
        t.write(
            "inc/left.xry",
            "include shared.xry\n#: Left flag\nvar left_v\n#: Left forbid\n#: id: p_left\nforbid left_v and not ok\n",
        );
        t.write("inc/right.xry", "include shared.xry\n#: Right invariant\n#: id: p_right\ninvariant left_v -> ok\n");
        let main = "mode bmc\nsteps 1\ninclude inc/left.xry\ninclude inc/right.xry\ninit ok and not left_v\n\
                    trans next.ok == ok and next.left_v == left_v\n#: Main final forbid\n#: id: p_main\nforbid not ok and left_v\n";
        t.write("main.xry", main);
        let spec = parse(main, Some(&t.0), Some("main.xry"));
        assert_eq!(spec.forbids.len(), 4);
        let ann = read_xry_annotations(main, Some(&t.0), Some("main.xry"), &spec).unwrap();
        for (i, (id, file)) in [
            ("p_shared", "inc/shared.xry"),
            ("p_left", "inc/left.xry"),
            ("p_right", "inc/right.xry"),
            ("p_main", "main.xry"),
        ]
        .into_iter()
        .enumerate()
        {
            let a = &ann.by_property[&("forbid".to_owned(), i)];
            assert_eq!((a.id.as_deref(), a.file.as_deref()), (Some(id), Some(file)), "forbid {i}");
        }
        assert_eq!(ann.by_id.len(), 4);
    }

    #[test]
    fn src_normalization_rules_and_dedup() {
        let t = TmpDir::new();
        t.write(
            "inc/sub.xry",
            "#: Included var with relative, anchor+line, abs, URL, and dup sources\n\
             #: src: docs/req.md#sec:1, specs/s.md:10:2#hdr, https://example.com/x#a:1\n\
             #: src: /abs/../etc/conf.txt, ../../../outside.md, a.md, sub/../a.md\nvar x\n",
        );
        let main = "mode bmc\nsteps 0\ninclude inc/sub.xry\ninit x\nforbid not x\n";
        t.write("main.xry", main);
        let ann = read(main, Some(&t.0), Some("main.xry")).unwrap();
        assert_eq!(
            ann.by_var["x"].src,
            s(&[
                "inc/docs/req.md#sec:1",
                "inc/specs/s.md:10:2#hdr",
                "https://example.com/x#a:1",
                "/etc/conf.txt",
                "../../outside.md",
                "inc/a.md",
            ])
        );
        let mem = read("mode bmc\nsteps 0\n#: src: docs/rel.md#L5\nvar y\ninit y\nforbid not y\n", None, None).unwrap();
        assert_eq!(mem.by_var["y"].src, s(&["docs/rel.md#L5"]));
        for bad in ["#L42", ":42"] {
            let e = read(&format!("mode bmc\nsteps 0\n#: src: {bad}\nvar z\ninit z\nforbid not z\n"), None, None).unwrap_err();
            assert!(e.message.contains("empty path in `src` reference"), "{e}");
        }
        // Drive and UNC forms go through `ntpath.normpath` (as Python does on every OS).
        assert_eq!(nt_normpath("C:/a/../b").replace('\\', "/"), "C:/b");
        assert_eq!(nt_splitroot("//server/share/x"), ("//server/share", "/", "x"));
        assert_eq!(posix_normpath("//a/./b/.."), "//a");
        assert_eq!(split_line_col("a.md:10:2"), ("a.md", ":10:2"));
        assert_eq!(split_line_col("a.md:10:"), ("a.md:10:", ""));
    }

    fn assert_err(text: &str, sub: &str, line: Option<usize>) -> AnnotationError {
        let e = read(text, None, Some("main.xry")).expect_err(sub);
        assert!(e.message.contains(sub), "{sub:?} not in {e}");
        if let Some(l) = line {
            assert_eq!(e.line, l, "{e}");
        }
        assert_eq!(e.file.as_deref(), Some("main.xry"));
        e
    }

    #[test]
    fn xry_error_matrix() {
        let cases: &[(&str, &str, usize)] = &[
            ("mode bmc\nsteps 0\n#:   \nvar x\ninit x\nforbid not x\n", "empty `#:`", 3),
            ("mode bmc\nsteps 0\n#: hello\n\nvar x\ninit x\nforbid not x\n", "blank line", 3),
            ("mode bmc\nsteps 0\nvar x\ninit x\nforbid not x\n#: trailing\n", "end of file", 6),
            ("#: bad\nmode bmc\nsteps 0\nvar x\ninit x\nforbid not x\n", "cannot be annotated", 1),
            ("mode bmc\n#: bad\nsteps 0\nvar x\ninit x\nforbid not x\n", "cannot be annotated", 2),
            ("mode bmc\nsteps 0\nvar x #: inline\ninit x\nforbid not x\n", "inline trailing `#:`", 3),
            ("mode bmc\nsteps 0\nvar x # note #: inline\ninit x\nforbid not x\n", "inline trailing `#:`", 3),
            ("mode bmc\nsteps 0\n#: line1\n#: line2 without key\nvar x\ninit x\nforbid not x\n", "expected `<key>: <value>`", 4),
            ("mode bmc\nsteps 0\n#: label:\nvar x\ninit x\nforbid not x\n", "empty value", 3),
            ("mode bmc\nsteps 0\n#: priority: high\nvar x\ninit x\nforbid not x\n", "unknown annotation key", 3),
            ("mode bmc\nsteps 0\n#: role: foo\nvar x\ninit x\nforbid not x\n", "reserved", 3),
            ("mode bmc\nsteps 0\n#: api: foo\nvar x\ninit x\nforbid not x\n", "reserved", 3),
            ("mode bmc\nsteps 0\n#: params: foo\nvar x\ninit x\nforbid not x\n", "reserved", 3),
            ("mode bmc\nsteps 0\n#: values: a=b\nvar x\ninit x\nforbid not x\n", "`values` is not allowed", 3),
            ("mode bmc\nsteps 0\n#: id: v_id\nvar x\ninit x\nforbid not x\n", "`id` is not allowed", 3),
            ("mode bmc\nsteps 0\n#: free text\n#: label: second\nvar x\ninit x\nforbid not x\n", "duplicate `label`", 4),
            ("mode bmc\nsteps 0\n#: id: p1\n#: id: p2\nvar x\ninit x\nforbid not x\nforbid x\n", "duplicate `id`", 4),
            ("mode bmc\nsteps 0\nvar x\ninit x\n#: id: \"P_Q\"\nforbid not x\n", "cannot be quoted", 5),
            ("mode bmc\nsteps 0\nvar x\ninit x\n#: id: F0\nforbid not x\n", "reserved positional property ID", 5),
            ("mode bmc\nsteps 0\nvar x\ninit x\n#: id: x\nforbid not x\n", "collides with", 5),
            ("mode bmc\nsteps 1\nvar x\ninit x\naction step_act: x => next.x\n#: id: step_act\nforbid not x\n", "collides with", 6),
            ("mode bmc\nsteps 0\nvar x\ninit x\n#: id: same\nforbid not x\n#: id: same\nforbid x\n", "duplicate annotation `id`", 7),
            ("mode bmc\nsteps 0\n#: values: a=1\nenum s = a | b\ninit s==a\nforbid s==b\n", "missing: b", 3),
            ("mode bmc\nsteps 0\n#: values: a=1, b=2, c=3\nenum s = a | b\ninit s==a\nforbid s==b\n", "unexpected: c", 3),
            ("mode bmc\nsteps 0\n#: values: a=1, a=2, b=3\nenum s = a | b\ninit s==a\nforbid s==b\n", "duplicate key 'a'", 3),
            ("mode bmc\nsteps 0\n#: values: a, b=2\nenum s = a | b\ninit s==a\nforbid s==b\n", "must have `=`", 3),
            ("mode bmc\nsteps 0\n#: values: a=, b=2\nenum s = a | b\ninit s==a\nforbid s==b\n", "empty label", 3),
            ("mode bmc\nsteps 0\n#: ref: A, , B\nvar x\ninit x\nforbid not x\n", "empty element", 3),
            ("mode bmc\nsteps 0\n#: ref: A,\nvar x\ninit x\nforbid not x\n", "empty element", 3),
            ("mode bmc\nsteps 0\n#: label: \"bad\\q\"\nvar x\ninit x\nforbid not x\n", "unsupported escape sequence '\\q'", 3),
            ("mode bmc\nsteps 0\n#: label: \"unclosed\nvar x\ninit x\nforbid not x\n", "unclosed double-quoted string", 3),
        ];
        for (text, sub, line) in cases {
            assert_err(text, sub, Some(*line));
        }
        // A normal comment that contains `#:` is allowed and annotates nothing.
        let ok = read("mode bmc\nsteps 0\n# Note: #: is doc syntax\nvar x\ninit x\nforbid not x\n", None, None).unwrap();
        assert!(ok.by_var.is_empty());
        // A `#` comment inside a block keeps it whole.
        let mid = read(
            "mode bmc\nsteps 0\nvar x\ninit x\n#: Preserved free-text label\n# regular comment inside block\n#: id: keep_both\nforbid not x\n",
            None,
            None,
        )
        .unwrap();
        assert_eq!(mid.by_id["keep_both"].doc_label.as_deref(), Some("Preserved free-text label"));
        // Full message, as `[xiryu] ANNOTATION ERROR:` prints it.
        let e = assert_err("mode bmc\nsteps 0\n#: values: a=1\nenum s = a | b\ninit s==a\nforbid s==b\n", "missing: b", None);
        assert_eq!(
            e.to_string(),
            "main.xry:3: `values` keys do not match declared values for `enum` `s` (missing: b)"
        );
        let no_file = read("mode bmc\nsteps 0\n#:\nvar x\ninit x\nforbid not x\n", None, None).unwrap_err();
        assert_eq!(no_file.to_string(), "line 3: empty `#:` annotation line");
    }

    #[test]
    fn include_boundary_errors() {
        let t = TmpDir::new();
        t.write("sub.xry", "var x\n");
        t.write("inc/sub.xry", "var x\n#: orphan at eof of sub\n");
        t.write("inc/ok.xry", "var x\n");
        let run = |text: &str| read(text, Some(&t.0), Some("main.xry")).unwrap_err();
        let e1 = run("mode bmc\nsteps 0\n#: before include\ninclude sub.xry\ninit x\nforbid not x\n");
        assert!(e1.message.contains("`include` cannot be annotated"));
        assert_eq!((e1.file.as_deref(), e1.line), (Some("main.xry"), 3));
        let e2 = run("mode bmc\nsteps 0\ninclude inc/sub.xry\ninit x\nforbid not x\n");
        assert!(e2.message.contains("end of file"));
        assert_eq!((e2.file.as_deref(), e2.line), (Some("inc/sub.xry"), 2));
        let e3 = run("mode bmc\nsteps 0\ninclude inc/ok.xry #: trailing\ninit x\nforbid not x\n");
        assert!(e3.message.contains("inline trailing `#:`"));
        assert_eq!((e3.file.as_deref(), e3.line), (Some("main.xry"), 3));
    }

    #[test]
    fn maps_and_indexed_actions_inherit_the_block() {
        let spec = "mode bmc\nsteps 1\n#: Lock owners\n#: ref: R-1\nmap held : alice | bob -> bool = false\n\
                    #: Take a lock\n#: x.conformance.role: client\naction lock(k in held): not held[k] => next.held[k]\n\
                    forbid held[alice] and held[bob]\n";
        let parsed = parse(spec, None, Some("m.xry"));
        let ann = read_xry_annotations(spec, None, Some("m.xry"), &parsed).unwrap();
        assert_eq!(ann.by_var.len(), parsed.maps[0].cells.len());
        for cell in &parsed.maps[0].cells {
            assert_eq!(ann.by_var[cell].refs, s(&["R-1"]));
            assert_eq!(ann.by_var[cell].target_name.as_deref(), Some(cell.as_str()));
        }
        assert_eq!(ann.by_action.len(), parsed.action_origins.len());
        for inst in parsed.action_origins.keys() {
            assert_eq!(ann.by_action[inst].ext, kv(&[("x.conformance.role", "client")]));
        }
        // The map and template names are identifiers of the spec: an `id` may not reuse them.
        let e = read(&format!("{spec}#: id: lock\nforbid not held[alice]\n"), None, Some("m.xry")).unwrap_err();
        assert!(e.message.contains("collides with"), "{e}");
    }

    fn schema_at(path: &Path) -> DeclarativeSchema {
        load_declarative_schema_from_source(&path.display().to_string(), None, None).expect("schema loads")
    }

    #[test]
    fn dsl_keywords_rename_pool_macros_containers_and_defaults_offset() {
        let t = TmpDir::new();
        t.write(
            "schema.toml",
            r#"[domain]
name = "custom_kw_test"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 2

[limits]
max_steps = 8
max_states = 8
max_pools = 2
max_pool_size = 4
max_pool_fields = 4
max_queues = 2
max_queue_cap = 4
max_bags = 2
max_bag_cap = 4

[features]
state_machine = true
initial_required = true
roles = true
users = true
flags = true
vars = true
ints = true
enums = true
init = true
assume = true
actions = true
raw_trans = true
raw_forbid = true
includes = true
pools = true
queues = true
bags = true

[keywords]
steps = "step_limit"
states = "phases"
initial = "start_phase"
transition = "step_op"
assume = "precond"
forbid = "ban"

[properties.ban_flag_phase]
kind = "forbid"
params = [{ name = "p", type = "state" }, { name = "f", type = "flag" }]
expr = "state == {p} and {f}"

[properties.req_guard]
kind = "assume"
params = [{ name = "f", type = "flag" }]
expr = "{f}"

[properties.boot_flag]
kind = "init"
params = [{ name = "f", type = "flag" }]
expr = "{f}"

[defaults]
forbids = ["false", "false"]
"#,
        );
        let schema = schema_at(&t.0.join("schema.toml"));
        t.write(
            "inc/common.dsl",
            "#: Cluster node pool\npool nodes 2 {\n  ready: bool = false\n  count: int 0..2 = 0\n}\n\
             #: Macro forbid in include\n#: id: inc_macro_forbid\nban_flag_phase active f1\n",
        );
        let main = [
            "mode bmc", "step_limit 2", "#: Lifecycle phases", "#: values: init_p=starting, active=running, done=finished",
            "phases init_p, active, done", "start_phase init_p", "roles op, admin", "#: Primary user account",
            "user alice: admin", "#: Paired flags", "flags f1, f2", "#: Audit slots", "records r1, r2", "#: Extra boolean",
            "var aux", "#: Retry budget", "counter retries 3", "#: Level gauge", "int lvl 0..2", "#: Submode enum",
            "#: values: lo=Low, hi=High", "enum sub = lo | hi", "#: Job FIFO", "queue jobs cap 2 of (j1, j2)",
            "#: Token bag", "bag tokens cap 2 of (t1, t2)", "include inc/common.dsl", "#: Init constraint",
            "#: id: c_init", "init lvl >= 0", "#: Boot macro", "#: id: m_init", "boot_flag f1",
            "#: Precondition directive", "#: id: c_pre", "precond retries <= 3", "#: Rule alias", "#: id: c_rule",
            "rule lvl <= 2", "#: Assume macro", "#: id: m_assume", "req_guard f1", "#: Deny rule", "#: id: d_op",
            "deny op go_active", "#: Raw trans", "#: id: c_trans", "trans next.lvl == lvl", "#: Raw ban property",
            "#: id: raw_ban_0", "ban state == done and not aux", "#: Second raw ban", "#: id: raw_ban_1",
            "ban state == done and retries == 3", "#: Transition over pool",
            "step_op go_active(n in nodes): init_p -> active by admin when not n.ready set n.ready, f2",
            "#: Clause action", "action step_sub: when sub == lo set aux", "#: Macro forbid in main",
            "#: id: main_macro_forbid", "ban_flag_phase done f2",
        ]
        .join("\n")
            + "\n";
        t.write("main.dsl", &main);
        let ann = read_dsl_annotations(&main, &schema, Some(&t.0), Some("main.dsl")).unwrap();
        assert_eq!(ann.by_var["state"].target_name.as_deref(), Some("state"));
        assert_eq!(
            ann.by_var["state"].values.as_deref(),
            Some(&kv(&[("init_p", "starting"), ("active", "running"), ("done", "finished")])[..])
        );
        for v in ["f1", "f2", "r1", "r2"] {
            assert_eq!(ann.by_var[v].target_name.as_deref(), Some(v));
        }
        let ln = |l: &str| (Some("main.dsl".to_owned()), main.lines().position(|x| x == l).unwrap() + 1);
        assert_eq!(ann.by_loc[&ln("flags f1, f2")].target_name, None);
        assert_eq!(ann.by_loc[&ln("records r1, r2")].target_name, None);
        for c in ["nodes", "jobs", "tokens"] {
            assert_eq!(ann.by_var[c].target_kind, "container");
        }
        assert_eq!(ann.by_action["go_active"].directive, "transition");
        assert_eq!(ann.by_action["step_sub"].directive, "action");
        assert_eq!(ann.by_loc[&ln("user alice: admin")].target_kind, "user");
        assert_eq!(ann.by_loc[&ln("user alice: admin")].target_name.as_deref(), Some("alice"));
        // defaults (2) -> raw bans (2, 3) -> macro forbids (include 4, main 5)
        let f = |i: usize| &ann.by_property[&("forbid".to_owned(), i)];
        assert_eq!(f(2).id.as_deref(), Some("raw_ban_0"));
        assert_eq!(f(3).id.as_deref(), Some("raw_ban_1"));
        assert_eq!(f(4).id.as_deref(), Some("inc_macro_forbid"));
        assert_eq!(f(4).directive, "macro:ban_flag_phase");
        assert_eq!(f(5).id.as_deref(), Some("main_macro_forbid"));
        assert_eq!(ann.by_id["m_init"].target_kind, "init");
        assert_eq!(ann.by_id["m_init"].prop_group, None);
        assert_eq!(ann.by_id["m_assume"].target_kind, "assume");
        assert_eq!(ann.by_id["d_op"].target_kind, "deny");
        // Surface keywords, macro names and container names are reserved for `id`.
        for id in ["ban", "phases", "ban_flag_phase", "nodes", "go_active", "forall", "steps", "state"] {
            let bad = main.replace("#: id: raw_ban_0", &format!("#: id: {id}"));
            let e = read_dsl_annotations(&bad, &schema, Some(&t.0), Some("main.dsl")).unwrap_err();
            assert!(
                matches!(&e, DslAnnotationError::Annotation(a) if a.message.contains("collides with")),
                "{id}: {e:?}"
            );
        }
    }

    #[test]
    fn dsl_reserved_keyword_sets_match_python() {
        // `declarative_schema._NON_RENAMEABLE_KEYWORDS` / `RENAMEABLE_KEYWORDS` (Python 3, Issue #137 P4a).
        let py_non_renameable = [
            "action", "actor", "always_eventually", "and", "apply", "bag", "by", "clear", "clear_record", "count",
            "counter", "dec", "deny", "dequeue", "do", "drop", "duplicate", "enqueue", "enum", "eventually", "exists",
            "fair", "false", "flags", "forall", "has_role", "havoc", "in", "inc", "include", "init", "insert", "int",
            "map", "mode", "next", "none", "not", "or", "pool", "queue", "record", "records", "rel", "remove", "reset",
            "roles", "rule", "set", "state", "strong_fair", "struct", "trans", "true", "type", "unchanged", "user",
            "var", "weak_fair", "when",
        ];
        for w in py_non_renameable {
            assert!(is_non_renameable_keyword(w), "{w}");
        }
        let mut renameable: Vec<&str> = RENAMEABLE_KEYWORDS_ORDER.to_vec();
        renameable.sort_unstable();
        assert_eq!(renameable, ["assume", "forbid", "initial", "states", "steps", "transition"]);
        for w in ["states", "steps", "forbid", "initial", "assume", "transition", "invariant", "rules", "x", "users"] {
            assert!(!is_non_renameable_keyword(w), "{w}");
        }
    }

    #[test]
    fn dsl_ltl_liveness_property_macros_and_fairness() {
        let schema = load_declarative_schema_from_source("protocol", None, None).unwrap();
        let text = "mode ltl_complete\nsteps 2\nvar req\nvar ack\ninit req and not ack\n\
                    action send_ack: req => next.ack and next.req\naction idle: true => true\n\
                    #: Weak fairness on ack\n#: id: wf_ack\nweak_fair send_ack\n#: Raw eventually\n#: id: ev_raw\neventually ack\n\
                    #: Macro inevitable\n#: id: ev_macro\ninevitable ack\n#: Raw always_eventually\n#: id: ae_raw\n\
                    always_eventually req -> ack\n#: Macro leads_to\n#: id: ae_macro\nleads_to req -> ack\n";
        let ann = read_dsl_annotations(text, &schema, None, None).unwrap();
        let p = |g: &str, i: usize| ann.by_property[&(g.to_owned(), i)].id.clone();
        assert_eq!(p("eventually", 0).as_deref(), Some("ev_raw"));
        assert_eq!(p("eventually", 1).as_deref(), Some("ev_macro"));
        assert_eq!(p("always_eventually", 0).as_deref(), Some("ae_raw"));
        assert_eq!(p("always_eventually", 1).as_deref(), Some("ae_macro"));
        assert_eq!(ann.by_id["wf_ack"].target_kind, "fairness");
    }

    #[test]
    fn dsl_pool_inner_annotation_error() {
        let schema = load_declarative_schema_from_source("cluster", None, None).unwrap();
        let bad = "mode induction\nsteps 1\npool nodes 2 {\n  #: field label inside pool is unsupported\n  healthy: bool = true\n}\n\
                   forbid not nodes[0].healthy\n";
        match read_dsl_annotations(bad, &schema, None, Some("pool.dsl")) {
            Err(DslAnnotationError::Annotation(e)) => {
                assert_eq!((e.file.as_deref(), e.line), (Some("pool.dsl"), 4));
                assert!(e.message.contains("pool"));
            }
            other => panic!("{other:?}"),
        }
        // A spec error is the parser's, not an annotation error.
        assert!(matches!(
            read_dsl_annotations("mode bmc\nsteps 1\nbogus x\n", &schema, None, None),
            Err(DslAnnotationError::Spec(_))
        ));
    }

    #[test]
    fn dsl_phase2_maps_sets_rels_and_structs_annotations() {
        let t = TmpDir::new();
        t.write(
            "maps.toml",
            "[domain]\nname = \"maps_ann\"\nextends = \"cluster\"\ndefault_mode = \"induction\"\n\
             allowed_modes = [\"bmc\", \"induction\"]\ndefault_steps = 1\n[features]\nmaps = true\npools = true\n",
        );
        let schema = schema_at(&t.0.join("maps.toml"));
        let text = "mode induction\nsteps 1\n\
            #: TLS config\nstruct cfg {\n  tls: bool = true\n}\n\
            #: Active members\nset members of (alice, bob) = {alice}\n\
            #: User records\nmap u : alice | bob -> {\n  active: bool = true\n}\n\
            #: Permissions\nrel perm : alice | bob, doc1 | doc2 = false\n\
            #: Generalized pool\npool workers {alice, bob} {\n  ready: bool = false\n}\n\
            forbid not cfg.tls and members.empty and not u[alice].active and perm[alice, doc1] and workers[alice].ready\n";
        let ann = read_dsl_annotations(text, &schema, Some(&t.0), Some("m.dsl")).unwrap();
        for cname in ["cfg", "members", "u", "perm", "workers"] {
            assert_eq!(ann.by_var[cname].target_kind, "container", "{cname}");
        }
    }

    #[test]
    fn dsl_multiline_map_brace_depth_annotations() {
        let t = TmpDir::new();
        t.write(
            "maps.toml",
            "[domain]\nname = \"maps_ann\"\nextends = \"cluster\"\ndefault_mode = \"bmc\"\n\
             allowed_modes = [\"bmc\"]\ndefault_steps = 1\n[features]\nmaps = true\npools = true\n",
        );
        let schema = schema_at(&t.0.join("maps.toml"));
        let text = "mode bmc\nsteps 1\n\
            #: User map\n\
            map u : {\n\
              alice, bob # } comment brace must be ignored\n\
            } -> {\n\
              forbid : bool = false\n\
              ok : bool = true\n\
            }\n\
            action flip(k in u): when not u[k].forbid set u[k].forbid\n\
            #: Real forbid\n\
            forbid u[alice].forbid and not u[alice].ok\n";
        let ann = read_dsl_annotations(text, &schema, Some(&t.0), Some("ml.dsl")).unwrap();
        assert_eq!(ann.by_var["u"].doc_label.as_deref(), Some("User map"));
        assert_eq!(ann.by_property[&("forbid".to_owned(), 0)].doc_label.as_deref(), Some("Real forbid"));
        assert!(!ann.by_property.contains_key(&("forbid".to_owned(), 1)));

        let bad = "mode bmc\nsteps 1\n\
            map u : {\n\
              alice, bob\n\
            } -> {\n\
              #: illegal inside record body\n\
              forbid : bool = false\n\
            }\n\
            forbid u[alice].forbid\n";
        assert!(matches!(
            read_dsl_annotations(bad, &schema, Some(&t.0), Some("bad.dsl")),
            Err(DslAnnotationError::Annotation(_))
        ));
    }

    #[test]
    fn find_annotation_key_in_dsl_cases() {
        let key = "x.frontend.origin";
        assert_eq!(find_annotation_key_in_dsl("#: x.frontend.origin: gen\n", key), Some(1));
        assert_eq!(find_annotation_key_in_dsl("#: id: P1 x.frontend.origin: gen\n", key), Some(1));
        assert_eq!(
            find_annotation_key_in_dsl("#: id: P1 src: \"foo x.frontend.origin: bar\"\n", key),
            None
        );
        assert_eq!(find_annotation_key_in_dsl("#: id: P1 x.frontend.origin:\n", key), Some(1));
        assert_eq!(
            find_annotation_key_in_dsl("mode bmc\n#: id: P1 x.frontend.origin: gen\n", key),
            Some(2)
        );
        assert_eq!(find_annotation_key_in_dsl("  #: id: P1 x.frontend.origin:\n", key), Some(1));
        assert_eq!(
            find_annotation_key_in_dsl("#: label: \"bad\\q\" x.frontend.origin: gen\n", key),
            Some(1)
        );
        assert_eq!(
            find_annotation_key_in_dsl("#: label: \"a \\\" x.frontend.origin: b\" id:\n", key),
            None
        );
        assert_eq!(
            find_annotation_key_in_dsl("#: label: \"a\\\\\" x.frontend.origin:\n", key),
            Some(1)
        );
    }
}
