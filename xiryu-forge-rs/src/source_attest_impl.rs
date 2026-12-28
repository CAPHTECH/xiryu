//! Volatile BoDD Phase B implementation for Issue #457 **Step 2/3**: native Rust
//! `xiryu trace attest`.
//!
//! Zero external crate dependencies. Zero `unwrap()`, `expect()`, `panic!()`, `todo!()`,
//! `unimplemented!()`, or direct FS/env/process I/O bypassing the injected Ports.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write as _;
use std::path::{Path, PathBuf};

use crate::json::write_json_str;
use crate::meta_common::printable;
use crate::py_text::{is_py_printable, py_decimal, py_isalnum, py_strip, py_utf8_reason};
use crate::source_attest_spec::{
    ActionAttestStatus, ActionReason, ActionReport, AttestError, AttestReason, AttestRequest,
    AttestSink, AttestStatus, CliArgs, CoverageReader, DispatchDecision, FileCoverage, FiredKind,
    LcovSummary, LocationReport, LocationResult, PathMap, RefinementSummary,
    RefinementTraceSummary, SourceAttestEngine, SourceFs, SrcKind, SrcLocation, StepObsCheck,
    StepOccurrence, TraceAttestReport, TraceObsCheck, TraceRefineCall, TraceRefinePort,
    LCOV_HITS_NOTE, MAX_LINE_DIGITS, MAX_LISTED_STEPS, MAX_UINT_DIGITS, SCHEMA_VERSION,
};
use crate::trace_refine_spec::{
    LoadedSpec, Outcome, TraceRefineReport, TraceRefineStatus, REJECTED_LABEL, STUTTER_LABEL,
    TRANS_LABEL,
};

const LCOV_KEYS: &[&str] = &[
    "TN", "VER", "SF", "FN", "FNDA", "FNF", "FNH", "FNL", "FNA", "BRDA", "BRF", "BRH", "DA", "LF",
    "LH", "MCDC",
];

const UNMODELED_RUN: &str = "whether the hits come from these traces (LCOV hits are cumulative \
over all --lcov inputs, not per trace or per action), branch outcomes within a line (BRDA), \
unchecked src entries (URLs, paths without a line or anchor), runs other than these traces, \
anything not declared in the spec";

/// Default Phase B implementation struct for [`SourceAttestEngine`].
#[derive(Debug, Default, Clone, Copy)]
pub struct DefaultSourceAttestEngine;

// ------------------------------------------------------------------ Argparse (CPython 3.13)

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OptKind {
    Help,
    Lcov,
    SrcRoot,
    PathMap,
    Jsonl,
    NoCheckInit,
    JsonOut,
    JsonCompact,
}

impl OptKind {
    fn takes_value(self) -> bool {
        matches!(
            self,
            Self::Lcov | Self::SrcRoot | Self::PathMap | Self::JsonOut
        )
    }

    fn canonical(self) -> &'static str {
        match self {
            Self::Help => "--help",
            Self::Lcov => "--lcov",
            Self::SrcRoot => "--src-root",
            Self::PathMap => "--path-map",
            Self::Jsonl => "--jsonl",
            Self::NoCheckInit => "--no-check-init",
            Self::JsonOut => "--json-out",
            Self::JsonCompact => "--json",
        }
    }
}

const LONG_OPTS: &[(&str, OptKind)] = &[
    ("--help", OptKind::Help),
    ("--lcov", OptKind::Lcov),
    ("--src-root", OptKind::SrcRoot),
    ("--path-map", OptKind::PathMap),
    ("--jsonl", OptKind::Jsonl),
    ("--no-check-init", OptKind::NoCheckInit),
    ("--json-out", OptKind::JsonOut),
    ("--json", OptKind::JsonCompact),
];

enum OptMatch {
    Matched(OptKind),
    Ambiguous(Vec<&'static str>),
    Unknown,
}

fn match_option(opt: &str) -> OptMatch {
    if opt == "-h" || (opt.starts_with("-h") && !opt.starts_with("--")) {
        return OptMatch::Matched(OptKind::Help);
    }
    if !opt.starts_with("--") {
        return OptMatch::Unknown;
    }
    for (name, kind) in LONG_OPTS {
        if *name == opt {
            return OptMatch::Matched(*kind);
        }
    }
    let matches: Vec<(&'static str, OptKind)> = LONG_OPTS
        .iter()
        .copied()
        .filter(|(name, _)| name.starts_with(opt))
        .collect();
    match matches.as_slice() {
        [] => OptMatch::Unknown,
        [(_, kind)] => OptMatch::Matched(*kind),
        many => OptMatch::Ambiguous(many.iter().map(|(n, _)| *n).collect()),
    }
}

fn normalize_display_path(path: &Path) -> String {
    let raw = path.to_string_lossy();
    let keep_double_slash = raw.starts_with("//") && !raw.starts_with("///");
    let mut normalized = PathBuf::new();
    for comp in path.components() {
        if comp != std::path::Component::CurDir {
            normalized.push(comp);
        }
    }
    if normalized.as_os_str().is_empty() {
        ".".to_owned()
    } else {
        let s = normalized.to_string_lossy();
        if keep_double_slash && s.starts_with('/') && !s.starts_with("//") {
            format!("/{s}")
        } else {
            s.into_owned()
        }
    }
}

fn collect_annotation_src_paths(
    anns: &crate::annotations::SpecAnnotations,
    base_dir: Option<&Path>,
) -> Vec<String> {
    let mut paths = BTreeSet::new();
    for ann in anns.by_loc.values() {
        for entry in &ann.src {
            if entry.contains("://") {
                continue;
            }
            let before = match entry.split_once('#') {
                Some((b, _)) => b,
                None => entry.as_str(),
            };
            let raw_path = match match_line_suffix(before) {
                Some((p, _)) if !strip_win_drive(p).contains(':') => p,
                _ => before,
            };
            if raw_path.is_empty() {
                continue;
            }
            let p = Path::new(raw_path);
            let resolved = if p.is_absolute() {
                p.to_path_buf()
            } else if let Some(base) = base_dir {
                base.join(p)
            } else {
                p.to_path_buf()
            };
            paths.insert(resolved.to_string_lossy().into_owned());
        }
    }
    paths.into_iter().collect()
}

fn is_option_token(s: &str) -> bool {
    s.starts_with('-') && s != "-"
}

// ------------------------------------------------------------------ LCOV helpers

fn is_ascii_uint(text: &str) -> bool {
    let t = py_strip(text);
    !t.is_empty() && t.len() <= MAX_UINT_DIGITS && t.bytes().all(|b| b.is_ascii_digit())
}

fn parse_uint(text: &str, what: &str, where_str: &str) -> Result<u128, AttestError> {
    let t = py_strip(text);
    if !is_ascii_uint(t) {
        let preview: String = text.chars().take(40).collect();
        return Err(AttestError::new(format!(
            "{where_str}: malformed LCOV {what} {preview:?} (expected a non-negative integer of at most {MAX_UINT_DIGITS} digits)"
        )));
    }
    t.parse::<u128>().map_err(|_| {
        AttestError::new(format!(
            "{where_str}: malformed LCOV {what} {t:?} (integer overflow)"
        ))
    })
}

fn parse_pos(text: &str, what: &str, where_str: &str) -> Result<u64, AttestError> {
    let v = parse_uint(text, what, where_str)?;
    if v < 1 {
        return Err(AttestError::new(format!(
            "{where_str}: LCOV {what} must be >= 1, got {v}"
        )));
    }
    u64::try_from(v).map_err(|_| {
        AttestError::new(format!("{where_str}: LCOV {what} out of range: {v}"))
    })
}

fn add_hits(slot: &mut u128, delta: u128, ctx: &str) -> Result<(), AttestError> {
    *slot = slot
        .checked_add(delta)
        .ok_or_else(|| AttestError::new(format!("{ctx}: hit counter overflow")))?;
    Ok(())
}

fn merge_file_coverage(
    dst: &mut FileCoverage,
    src: &FileCoverage,
    ctx: &str,
) -> Result<(), AttestError> {
    for (&ln, &h) in &src.lines {
        let entry = dst.lines.entry(ln).or_insert(0);
        add_hits(entry, h, ctx)?;
    }
    for (name, starts) in &src.functions {
        dst.functions
            .entry(name.clone())
            .or_default()
            .extend(starts.iter().copied());
    }
    for (name, &h) in &src.function_hits {
        let entry = dst.function_hits.entry(name.clone()).or_insert(0);
        add_hits(entry, h, ctx)?;
    }
    dst.has_function_records = dst.has_function_records || src.has_function_records;
    dst.referenced_lines
        .extend(src.referenced_lines.iter().copied());
    Ok(())
}

// ------------------------------------------------------------------ `#: src:` helpers

fn strip_win_drive(s: &str) -> &str {
    let bytes = s.as_bytes();
    if bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && (bytes[2] == b'/' || bytes[2] == b'\\')
    {
        &s[2..]
    } else {
        s
    }
}

fn all_py_digits(s: &str) -> bool {
    !s.is_empty() && s.chars().all(|c| py_decimal(c).is_some())
}

/// Emulate Python regex `^(.*?):(\d+)(?::\d+)?$` (with Unicode `\d` via `py_decimal`).
fn match_line_suffix(s: &str) -> Option<(&str, &str)> {
    for (idx, ch) in s.char_indices() {
        if ch != ':' {
            continue;
        }
        let rest = &s[idx + 1..];
        match rest.split_once(':') {
            None => {
                if all_py_digits(rest) {
                    return Some((&s[..idx], rest));
                }
            }
            Some((line_part, col_part)) => {
                if all_py_digits(line_part) && all_py_digits(col_part) {
                    return Some((&s[..idx], line_part));
                }
            }
        }
    }
    None
}

fn is_anchor_start(c: char) -> bool {
    c.is_ascii_alphabetic() || c == '_'
}

fn is_anchor_cont(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_'
}

fn is_valid_anchor_name(name: &str) -> bool {
    if name.is_empty() {
        return false;
    }
    for seg in name.split('.') {
        let mut chars = seg.chars();
        let Some(first) = chars.next() else {
            return false;
        };
        if !is_anchor_start(first) || !chars.all(is_anchor_cont) {
            return false;
        }
    }
    true
}

fn is_py_word_char(c: char) -> bool {
    c == '_' || py_isalnum(c)
}

/// Match `(?<![\w-])xiryu-anchor:[ \t]*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)(?![\w.-])`.
fn find_anchor_markers(line: &str) -> Vec<&str> {
    const NEEDLE: &str = "xiryu-anchor:";
    let mut found = Vec::new();
    let mut search_from = 0usize;
    while let Some(rel) = line[search_from..].find(NEEDLE) {
        let pos = search_from + rel;
        search_from = pos + NEEDLE.len();

        if let Some(prev) = line[..pos].chars().next_back() {
            if is_py_word_char(prev) || prev == '-' {
                continue;
            }
        }

        let after_colon = &line[pos + NEEDLE.len()..];
        let trimmed = after_colon.trim_start_matches([' ', '\t']);
        let Some(first) = trimmed.chars().next() else {
            continue;
        };
        if !is_anchor_start(first) {
            continue;
        }

        let mut end = first.len_utf8();
        while end < trimmed.len() {
            let rest = &trimmed[end..];
            let Some(ch) = rest.chars().next() else {
                break;
            };
            if is_anchor_cont(ch) {
                end += ch.len_utf8();
            } else if ch == '.' {
                let after_dot = &rest[1..];
                if let Some(next_ch) = after_dot.chars().next() {
                    if is_anchor_start(next_ch) {
                        end += 1 + next_ch.len_utf8();
                        continue;
                    }
                }
                break;
            } else {
                break;
            }
        }

        if let Some(next) = trimmed[end..].chars().next() {
            if is_py_word_char(next) || next == '.' || next == '-' {
                continue;
            }
        }

        found.push(&trimmed[..end]);
    }
    found
}

// ------------------------------------------------------------------ Source file loading

struct SourceCache<'a> {
    base_dir: Option<PathBuf>,
    fs: &'a dyn SourceFs,
    files: BTreeMap<PathBuf, Vec<String>>,
}

impl<'a> SourceCache<'a> {
    fn new(base_dir: Option<PathBuf>, fs: &'a dyn SourceFs) -> Self {
        Self {
            base_dir,
            fs,
            files: BTreeMap::new(),
        }
    }

    fn load(&mut self, rel: &str, ctx: &str) -> Result<(PathBuf, &[String]), AttestError> {
        let p = Path::new(rel);
        let full = if p.is_absolute() {
            p.to_path_buf()
        } else {
            let Some(base) = &self.base_dir else {
                return Err(AttestError::new(format!(
                    "{ctx}: relative `src:` path {rel:?} needs SPEC to be a regular file"
                )));
            };
            base.join(p)
        };
        let key = self.fs.canonicalize(&full)?;
        if !self.files.contains_key(&key) {
            let data = self.fs.read_bytes(&full).map_err(|e| {
                AttestError::new(format!("{ctx}: cannot read source file {rel:?}: {e}"))
            })?;
            let decoded = std::str::from_utf8(&data).map_err(|e| {
                AttestError::new(format!(
                    "{ctx}: source file {rel:?} is not UTF-8 text ({})",
                    py_utf8_reason(&data, &e)
                ))
            })?;
            let text = decoded.strip_prefix('\u{feff}').unwrap_or(decoded);
            let mut line_no = 1usize;
            let mut chars = text.chars().peekable();
            while let Some(ch) = chars.next() {
                let is_foreign = match ch {
                    '\r' => chars.peek() != Some(&'\n'),
                    '\u{2028}' | '\u{2029}' | '\u{0085}' => true,
                    '\n' => {
                        line_no += 1;
                        false
                    }
                    _ => false,
                };
                if is_foreign {
                    return Err(AttestError::new(format!(
                        "{ctx}: source file {rel:?} contains a line break other than LF / CRLF ({ch:?} at line {line_no}); line numbers would disagree with the coverage tool"
                    )));
                }
            }
            let mut lines: Vec<String> = text.split('\n').map(str::to_owned).collect();
            if lines.last().is_some_and(String::is_empty) {
                lines.pop();
            }
            self.files.insert(key.clone(), lines);
        }
        let lines = self
            .files
            .get(&key)
            .map(Vec::as_slice)
            .ok_or_else(|| AttestError::new(format!("{ctx}: failed to cache source file {rel:?}")))?;
        Ok((key, lines))
    }
}

fn locate_src(
    loc: &SrcLocation,
    action: &str,
    sources: &mut SourceCache<'_>,
    coverage: &BTreeMap<PathBuf, FileCoverage>,
    stale_checked: &mut BTreeSet<PathBuf>,
) -> Result<LocationReport, AttestError> {
    let mut out = LocationReport {
        src: loc.raw.clone(),
        kind: loc.kind,
        checked: loc.is_checked(),
        file: loc.path.clone(),
        line: loc.line,
        function: if loc.kind == SrcKind::Function {
            loc.name.clone()
        } else {
            None
        },
        anchor: if loc.kind == SrcKind::Anchor {
            loc.name.clone()
        } else {
            None
        },
        hits: None,
        result: LocationResult::Unchecked,
    };
    if !loc.is_checked() {
        return Ok(out);
    }
    let Some(rel_path) = loc.path.as_deref() else {
        return Err(AttestError::new(format!(
            "action `{action}`: `src: {}` has an empty path",
            loc.raw
        )));
    };
    let ctx = format!("action `{action}`: `src: {}`", loc.raw);
    let (key, lines) = sources.load(rel_path, &ctx)?;
    let n_lines = lines.len() as u64;
    let cov = coverage.get(&key);
    if let Some(cov) = cov {
        if stale_checked.insert(key.clone()) {
            let max_too_far = cov
                .lines
                .keys()
                .copied()
                .chain(cov.functions.values().flat_map(|s| s.iter().copied()))
                .chain(cov.referenced_lines.iter().copied())
                .filter(|&ln| ln > n_lines)
                .max();
            if let Some(ln) = max_too_far {
                return Err(AttestError::new(format!(
                    "{ctx}: LCOV refers to line {ln} but {rel_path:?} has {n_lines} line(s); the coverage is stale (regenerate it from the current source)"
                )));
            }
        }
    }

    let target_line = match loc.kind {
        SrcKind::Line => {
            let ln = loc.line.ok_or_else(|| {
                AttestError::new(format!("{ctx}: missing line number"))
            })?;
            if ln > n_lines {
                return Err(AttestError::new(format!(
                    "{ctx}: line {ln} is past the end of {rel_path:?} ({n_lines} line(s)); line drift?"
                )));
            }
            ln
        }
        SrcKind::Anchor => {
            let target_name = loc.name.as_deref().ok_or_else(|| {
                AttestError::new(format!("{ctx}: missing anchor name"))
            })?;
            let mut found = Vec::new();
            for (idx, text) in lines.iter().enumerate() {
                for name in find_anchor_markers(text) {
                    if name == target_name {
                        found.push((idx + 1) as u64);
                    }
                }
            }
            if found.is_empty() {
                return Err(AttestError::new(format!(
                    "{ctx}: no `xiryu-anchor: {target_name}` marker in {rel_path:?}"
                )));
            }
            if found.len() > 1 {
                let joined = found
                    .iter()
                    .map(u64::to_string)
                    .collect::<Vec<_>>()
                    .join(", ");
                return Err(AttestError::new(format!(
                    "{ctx}: `xiryu-anchor: {target_name}` appears {} times in {rel_path:?} (lines {joined}); anchors must be unique per file",
                    found.len()
                )));
            }
            let ln = found[0];
            out.line = Some(ln);
            ln
        }
        SrcKind::Function => {
            let fname = loc.name.as_deref().ok_or_else(|| {
                AttestError::new(format!("{ctx}: missing function name"))
            })?;
            let Some(cov) = cov else {
                out.result = LocationResult::FileNotInLcov;
                return Ok(out);
            };
            if !cov.has_function_records {
                return Err(AttestError::new(format!(
                    "{ctx}: the LCOV for {rel_path:?} has no function records (FN/FNL); use `#@NAME` or `:LINE`"
                )));
            }
            let Some(starts) = cov.functions.get(fname).filter(|s| !s.is_empty()) else {
                return Err(AttestError::new(format!(
                    "{ctx}: no LCOV function named {fname:?} in {rel_path:?} (renamed?)"
                )));
            };
            if starts.len() > 1 {
                let joined = starts
                    .iter()
                    .map(u64::to_string)
                    .collect::<Vec<_>>()
                    .join(", ");
                return Err(AttestError::new(format!(
                    "{ctx}: LCOV function {fname:?} is ambiguous in {rel_path:?} (lines {joined})"
                )));
            }
            if let Some(&start) = starts.iter().next() {
                out.line = Some(start);
            }
            let hits = cov.function_hits.get(fname).copied().unwrap_or(0);
            out.hits = Some(hits);
            out.result = if hits > 0 {
                LocationResult::Hit
            } else {
                LocationResult::NotExecuted
            };
            return Ok(out);
        }
        SrcKind::Url | SrcKind::PathOnly => return Ok(out),
    };

    let Some(cov) = cov else {
        out.result = LocationResult::FileNotInLcov;
        return Ok(out);
    };
    let Some(&hits) = cov.lines.get(&target_line) else {
        out.result = LocationResult::NotInstrumented;
        return Ok(out);
    };
    out.hits = Some(hits);
    out.result = if hits > 0 {
        LocationResult::Hit
    } else {
        LocationResult::NotExecuted
    };
    Ok(out)
}

// ------------------------------------------------------------------ Report consistency

fn is_allowed_refine_status(st: TraceRefineStatus) -> bool {
    matches!(
        st,
        TraceRefineStatus::Conforms
            | TraceRefineStatus::InvalidTrace
            | TraceRefineStatus::RefinementViolated
    )
}

fn check_refine_report(
    engine: &DefaultSourceAttestEngine,
    report: &TraceRefineReport,
    spec: &LoadedSpec,
    call: &TraceRefineCall,
    refine_port: &dyn TraceRefinePort,
) -> Result<(), AttestError> {
    let bad = |where_str: &str, why: &str| {
        AttestError::new(format!(
            "trace attest: {where_str}: the trace refine report {why} (no verdict)"
        ))
    };

    // 1. Shape & allowed status.
    if !is_allowed_refine_status(report.status) {
        return Err(bad(
            "report",
            &format!(
                "has status {:?}, expected one of CONFORMS, INVALID_TRACE, REFINEMENT_VIOLATED",
                report.status.as_str()
            ),
        ));
    }
    if report.traces.is_empty() {
        return Err(bad("report", "has no list of traces"));
    }
    for (k, tr) in report.traces.iter().enumerate() {
        if !is_allowed_refine_status(tr.status) {
            return Err(bad(
                &format!("trace #{k}"),
                &format!("has invalid status {:?}", tr.status.as_str()),
            ));
        }
    }
    if report.status != TraceRefineStatus::Conforms {
        return Ok(());
    }

    // 2. Binding to raw input traces (public -> internal action map).
    let mut action_in: BTreeMap<&str, &str> = BTreeMap::new();
    for a in &spec.spec.actions {
        let pub_name = spec
            .spec
            .public_names
            .get(&a.name)
            .map_or(a.name.as_str(), String::as_str);
        action_in.insert(pub_name, a.name.as_str());
    }
    let parsed = refine_port
        .parse_input_traces(
            spec,
            &call.obs_text,
            &call.obs_name,
            &call.traces,
            call.jsonl,
        )
        .map_err(|e| {
            AttestError::new(format!(
                "trace attest: re-reading the input traces failed ({e}) (no verdict)"
            ))
        })?;
    if report.traces.len() != parsed.len() {
        return Err(bad(
            "report",
            &format!(
                "lists {} trace(s), the input has {}",
                report.traces.len(),
                parsed.len()
            ),
        ));
    }
    for (res, tr) in report.traces.iter().zip(parsed.iter()) {
        if res.trace != tr.name || res.steps.len() != tr.steps.len() {
            return Err(bad(
                &tr.name,
                &format!(
                    "does not list the {} input step(s) of this trace in input order",
                    tr.steps.len()
                ),
            ));
        }
        for (t, (info, raw_step)) in res.steps.iter().zip(tr.steps.iter()).enumerate() {
            let expected_internal = match raw_step.action.as_deref() {
                None => None,
                Some(pub_act) => {
                    let Some(&internal_act) = action_in.get(pub_act) else {
                        return Err(AttestError::new(format!(
                            "trace attest: {} step {t}: undeclared action {pub_act:?} (no verdict)",
                            tr.name
                        )));
                    };
                    Some(internal_act)
                }
            };
            if info.index != t
                || info.outcome != raw_step.outcome
                || info.internal.action.as_deref() != expected_internal
            {
                return Err(bad(
                    &format!("{} step {t}", tr.name),
                    &format!(
                        "disagrees with the input step (action {:?}, outcome {:?})",
                        raw_step.action,
                        raw_step.outcome.as_str()
                    ),
                ));
            }
        }
    }

    // 3. Recomputation equality.
    let again = refine_port.refine(call).map_err(|e| {
        AttestError::new(format!(
            "trace attest: re-checking the input traces failed ({e}) (no verdict)"
        ))
    })?;
    if report != &again {
        return Err(bad("report", "differs from the recomputation"));
    }

    // 4. Explanation rule.
    let checks: Vec<TraceObsCheck> = report
        .traces
        .iter()
        .map(|tr| TraceObsCheck {
            trace: tr.trace.clone(),
            steps: tr
                .steps
                .iter()
                .map(|st| StepObsCheck {
                    index: st.index,
                    outcome: st.outcome,
                    internal_action: st.internal.action.clone(),
                    internal_explanations: st.internal.explanations.clone(),
                    internal_certain_label: st.internal.certain_label.clone(),
                    observed: st.observed.clone(),
                })
                .collect(),
        })
        .collect();
    let action_names: Vec<String> = spec.spec.actions.iter().map(|a| a.name.clone()).collect();
    engine.check_explanation_rule(&checks, &action_names)
}

struct FiredInfo {
    certain: bool,
    steps: usize,
    at: Vec<StepOccurrence>,
}

fn is_special_label(label: &str) -> bool {
    label == STUTTER_LABEL || label == TRANS_LABEL || label == REJECTED_LABEL
}

fn collect_fired_actions(
    report: &TraceRefineReport,
    action_names: &[String],
) -> Result<BTreeMap<String, FiredInfo>, AttestError> {
    let known: BTreeSet<&str> = action_names.iter().map(String::as_str).collect();
    let mut fired: BTreeMap<String, FiredInfo> = BTreeMap::new();
    for res in &report.traces {
        if res.status != TraceRefineStatus::Conforms {
            continue;
        }
        for info in &res.steps {
            for label in &info.internal.explanations {
                if is_special_label(label) {
                    continue;
                }
                let ent = fired.entry(label.clone()).or_insert_with(|| FiredInfo {
                    certain: false,
                    steps: 0,
                    at: Vec::new(),
                });
                ent.steps += 1;
                if info.internal.certain_label.as_deref() == Some(label.as_str()) {
                    ent.certain = true;
                }
                if ent.at.len() < MAX_LISTED_STEPS {
                    ent.at.push(StepOccurrence {
                        trace: res.trace.clone(),
                        step: info.index,
                    });
                }
            }
        }
    }
    let unknown: Vec<String> = fired
        .keys()
        .filter(|k| !known.contains(k.as_str()))
        .map(|k| format!("{k:?}"))
        .collect();
    if !unknown.is_empty() {
        return Err(AttestError::new(format!(
            "trace attest: the trace refine report names {} label(s) that are not actions of the spec: {} (no verdict)",
            unknown.len(),
            unknown.join(", ")
        )));
    }
    Ok(fired)
}

fn assurance_text(status: AttestStatus) -> &'static str {
    match status {
        AttestStatus::Attested => {
            "dynamic evidence that every checked `#: src:` location of every fired action has hits > 0 in the supplied coverage; not a proof that these executions produced the traces"
        }
        AttestStatus::UnattestedSourceExecution => {
            "no attestation: some fired action (or every step) lacks executed source evidence; not a proof of anything"
        }
        AttestStatus::RefinementViolated | AttestStatus::InvalidTrace => {
            "no attestation: source execution not judged because a trace does not refine the spec; not a proof"
        }
    }
}

// ------------------------------------------------------------------ Stdin check

fn is_stdin_target(arg: &str) -> bool {
    if arg == "-" {
        return true;
    }
    if cfg!(windows) {
        return false;
    }
    if matches!(arg, "/dev/stdin" | "/dev/fd/0" | "/proc/self/fd/0") {
        return true;
    }
    if let Some(rest) = arg.strip_prefix("/proc/") {
        if let Some(pid) = rest.strip_suffix("/fd/0") {
            return !pid.is_empty() && pid.bytes().all(|b| b.is_ascii_digit());
        }
    }
    false
}

// ------------------------------------------------------------------ JSON formatting

struct JsonWriter {
    out: String,
    compact: bool,
    depth: usize,
}

impl JsonWriter {
    fn new(compact: bool) -> Self {
        Self {
            out: String::with_capacity(512),
            compact,
            depth: 0,
        }
    }

    fn push_indent(&mut self) {
        if !self.compact {
            for _ in 0..self.depth {
                self.out.push_str("  ");
            }
        }
    }

    fn push_nl(&mut self) {
        if !self.compact {
            self.out.push('\n');
        }
    }

    fn push_sep(&mut self) {
        if self.compact {
            self.out.push(':');
        } else {
            self.out.push_str(": ");
        }
    }

    fn write_key(&mut self, key: &str, first: &mut bool) {
        if !*first {
            self.out.push(',');
            self.push_nl();
        }
        *first = false;
        self.push_indent();
        write_json_str(key, &mut self.out);
        self.push_sep();
    }

    fn write_str_val(&mut self, s: &str) {
        write_json_str(s, &mut self.out);
    }

    fn write_opt_str(&mut self, s: Option<&str>) {
        match s {
            Some(v) => write_json_str(v, &mut self.out),
            None => self.out.push_str("null"),
        }
    }

    fn write_opt_u64(&mut self, v: Option<u64>) {
        match v {
            Some(n) => {
                let _ = write!(self.out, "{n}");
            }
            None => self.out.push_str("null"),
        }
    }

    fn write_opt_u128(&mut self, v: Option<u128>) {
        match v {
            Some(n) => {
                let _ = write!(self.out, "{n}");
            }
            None => self.out.push_str("null"),
        }
    }

    fn write_opt_usize(&mut self, v: Option<usize>) {
        match v {
            Some(n) => {
                let _ = write!(self.out, "{n}");
            }
            None => self.out.push_str("null"),
        }
    }

    fn write_str_array(&mut self, items: &[String]) {
        if items.is_empty() {
            self.out.push_str("[]");
            return;
        }
        self.out.push('[');
        self.push_nl();
        self.depth += 1;
        for (i, item) in items.iter().enumerate() {
            if i > 0 {
                self.out.push(',');
                self.push_nl();
            }
            self.push_indent();
            write_json_str(item, &mut self.out);
        }
        self.push_nl();
        self.depth -= 1;
        self.push_indent();
        self.out.push(']');
    }

    fn write_opt_str_array(&mut self, items: Option<&[String]>) {
        match items {
            Some(xs) => self.write_str_array(xs),
            None => self.out.push_str("null"),
        }
    }

    fn write_pair_array(&mut self, items: &[(String, String)]) {
        if items.is_empty() {
            self.out.push_str("[]");
            return;
        }
        self.out.push('[');
        self.push_nl();
        self.depth += 1;
        for (i, (a, b)) in items.iter().enumerate() {
            if i > 0 {
                self.out.push(',');
                self.push_nl();
            }
            self.push_indent();
            self.out.push('[');
            self.push_nl();
            self.depth += 1;
            self.push_indent();
            write_json_str(a, &mut self.out);
            self.out.push(',');
            self.push_nl();
            self.push_indent();
            write_json_str(b, &mut self.out);
            self.push_nl();
            self.depth -= 1;
            self.push_indent();
            self.out.push(']');
        }
        self.push_nl();
        self.depth -= 1;
        self.push_indent();
        self.out.push(']');
    }
}

// ------------------------------------------------------------------ Engine impl

impl DefaultSourceAttestEngine {
    fn attest_with_sources(
        &self,
        req: &AttestRequest,
        fs: &dyn SourceFs,
        refine_port: &dyn TraceRefinePort,
    ) -> Result<(TraceAttestReport, Vec<String>), AttestError> {
        if req.lcovs.is_empty() {
            return Err(AttestError::new(
                "trace attest needs at least one --lcov file",
            ));
        }

        // Parse & merge all LCOV inputs BEFORE invoking refine_port.refine.
        let mut parsed_lcovs = Vec::with_capacity(req.lcovs.len());
        for lcov in &req.lcovs {
            parsed_lcovs.push((lcov.name.clone(), self.parse_lcov(&lcov.text, &lcov.name)?));
        }
        let coverage = self.merge_coverage(
            &parsed_lcovs,
            req.src_root.as_deref(),
            &req.path_maps,
            fs,
        )?;

        let spec = refine_port.load_spec(
            &req.spec_text,
            req.base_dir.as_deref(),
            req.source_name.as_deref(),
        )?;

        let call = TraceRefineCall {
            spec_text: req.spec_text.clone(),
            obs_text: req.obs_text.clone(),
            traces: req.traces.clone(),
            base_dir: req.base_dir.clone(),
            source_name: req.source_name.clone(),
            obs_name: req.obs_name.clone(),
            jsonl: req.jsonl,
            check_init: req.check_init,
        };
        let refine_report = refine_port.refine(&call)?;
        let anns = refine_port.read_annotations(
            &spec,
            &req.spec_text,
            req.base_dir.as_deref(),
            req.source_name.as_deref(),
        )?;

        check_refine_report(self, &refine_report, &spec, &call, refine_port)?;

        let refinement = RefinementSummary {
            status: refine_report.status,
            traces: refine_report
                .traces
                .iter()
                .map(|r| RefinementTraceSummary {
                    trace: r.trace.clone(),
                    status: r.status,
                    reason_code: r.reason_code.map(|c| c.as_str().to_owned()),
                    failed_step: r.failed_step,
                })
                .collect(),
        };
        let lcov_summary = LcovSummary {
            inputs: req.lcovs.iter().map(|l| l.name.clone()).collect(),
            source_files: coverage.len(),
            src_root: req.src_root.as_deref().map(normalize_display_path),
            path_map: req
                .path_maps
                .iter()
                .map(|pm| (pm.from.clone(), pm.to.clone()))
                .collect(),
            hits: LCOV_HITS_NOTE.to_owned(),
        };

        if matches!(
            refine_report.status,
            TraceRefineStatus::InvalidTrace | TraceRefineStatus::RefinementViolated
        ) {
            let status = if refine_report.status == TraceRefineStatus::InvalidTrace {
                AttestStatus::InvalidTrace
            } else {
                AttestStatus::RefinementViolated
            };
            let mut report = TraceAttestReport {
                schema: SCHEMA_VERSION.to_owned(),
                status,
                exit_code: status.exit_code(),
                reason_code: None,
                assurance: assurance_text(status).to_owned(),
                check_init: req.check_init,
                refinement,
                lcov: lcov_summary,
                actions: None,
                unattested_actions: None,
                unfired_actions: None,
                scope: String::new(),
                unmodeled: String::new(),
            };
            let (scope, unmodeled) = self.scope_contract(&report);
            report.scope = scope;
            report.unmodeled = unmodeled;
            let src_paths = collect_annotation_src_paths(&anns, req.base_dir.as_deref());
            return Ok((report, src_paths));
        }

        let action_names: Vec<String> = spec.spec.actions.iter().map(|a| a.name.clone()).collect();
        let fired = collect_fired_actions(&refine_report, &action_names)?;
        let canon_base = match &req.base_dir {
            Some(b) => Some(fs.canonicalize(b)?),
            None => None,
        };
        let mut sources = SourceCache::new(canon_base, fs);
        let mut stale_checked: BTreeSet<PathBuf> = BTreeSet::new();
        let mut actions = Vec::new();
        let mut unfired_actions = Vec::new();

        for name in &action_names {
            let shown = spec
                .spec
                .public_names
                .get(name)
                .map_or(name.as_str(), String::as_str);
            let Some(info) = fired.get(name) else {
                unfired_actions.push(shown.to_owned());
                continue;
            };
            let srcs: &[String] = anns
                .by_action
                .get(name)
                .map_or(&[], |ann| ann.src.as_slice());
            let mut locs = Vec::with_capacity(srcs.len());
            for entry in srcs {
                let parsed_loc = self.parse_src_entry(entry, shown)?;
                locs.push(locate_src(
                    &parsed_loc,
                    shown,
                    &mut sources,
                    &coverage,
                    &mut stale_checked,
                )?);
            }
            let checked_any = locs.iter().any(|l| l.checked);
            let reason = if srcs.is_empty() {
                Some(ActionReason::SrcMissing)
            } else if !checked_any {
                Some(ActionReason::SrcNotCheckable)
            } else if locs
                .iter()
                .any(|l| l.checked && l.result != LocationResult::Hit)
            {
                Some(ActionReason::SrcNotExecuted)
            } else {
                None
            };
            actions.push(ActionReport {
                action: shown.to_owned(),
                fired: if info.certain {
                    FiredKind::Certain
                } else {
                    FiredKind::Possible
                },
                steps: info.steps,
                at: info.at.clone(),
                status: if reason.is_none() {
                    ActionAttestStatus::Attested
                } else {
                    ActionAttestStatus::Unattested
                },
                reason_code: reason,
                locations: locs,
            });
        }

        let unattested: Vec<String> = actions
            .iter()
            .filter(|a| a.status != ActionAttestStatus::Attested)
            .map(|a| a.action.clone())
            .collect();
        let (status, reason_code) = if actions.is_empty() {
            (
                AttestStatus::UnattestedSourceExecution,
                Some(AttestReason::NoFiredAction),
            )
        } else if !unattested.is_empty() {
            (
                AttestStatus::UnattestedSourceExecution,
                Some(AttestReason::UnattestedAction),
            )
        } else {
            (AttestStatus::Attested, None)
        };

        let mut report = TraceAttestReport {
            schema: SCHEMA_VERSION.to_owned(),
            status,
            exit_code: status.exit_code(),
            reason_code,
            assurance: assurance_text(status).to_owned(),
            check_init: req.check_init,
            refinement,
            lcov: lcov_summary,
            actions: Some(actions),
            unattested_actions: Some(unattested),
            unfired_actions: Some(unfired_actions),
            scope: String::new(),
            unmodeled: String::new(),
        };
        let (scope, unmodeled) = self.scope_contract(&report);
        report.scope = scope;
        report.unmodeled = unmodeled;
        let src_paths = collect_annotation_src_paths(&anns, req.base_dir.as_deref());
        Ok((report, src_paths))
    }
}

impl SourceAttestEngine for DefaultSourceAttestEngine {
    fn classify_dispatch(&self, argv: &[String]) -> DispatchDecision {
        let mut spec: Option<String> = None;
        let mut obs: Option<String> = None;
        let mut traces: Vec<String> = Vec::new();
        let mut lcovs: Vec<String> = Vec::new();
        let mut src_root: Option<String> = None;
        let mut path_maps: Vec<String> = Vec::new();
        let mut jsonl = false;
        let mut check_init = true;
        let mut json_out: Option<String> = None;
        let mut json_compact = false;

        let mut after_double_dash = false;
        let mut traces_closed = false;
        let mut unrecognized: Vec<String> = Vec::new();
        let mut i = 0usize;

        while i < argv.len() {
            let tok = &argv[i];
            if !after_double_dash && tok == "--" {
                after_double_dash = true;
                i += 1;
                continue;
            }
            if !after_double_dash && is_option_token(tok) {
                if !traces.is_empty() {
                    traces_closed = true;
                }
                let (opt_name, eq_val) = match tok.split_once('=') {
                    Some((name, val)) if name.starts_with("--") => (name, Some(val)),
                    _ => (tok.as_str(), None),
                };
                match match_option(opt_name) {
                    OptMatch::Unknown => {
                        unrecognized.push(tok.clone());
                        i += 1;
                        continue;
                    }
                    OptMatch::Ambiguous(candidates) => {
                        return DispatchDecision::Error(format!(
                            "ambiguous option: {opt_name} could match {}",
                            candidates.join(", ")
                        ));
                    }
                    OptMatch::Matched(kind) => {
                        if kind.takes_value() {
                            let val = if let Some(v) = eq_val {
                                v.to_owned()
                            } else {
                                let Some(next) = argv.get(i + 1) else {
                                    return DispatchDecision::Error(format!(
                                        "argument {}: expected one argument",
                                        kind.canonical()
                                    ));
                                };
                                if is_option_token(next) {
                                    return DispatchDecision::Error(format!(
                                        "argument {}: expected one argument",
                                        kind.canonical()
                                    ));
                                }
                                i += 1;
                                next.clone()
                            };
                            match kind {
                                OptKind::Lcov => lcovs.push(val),
                                OptKind::SrcRoot => src_root = Some(val),
                                OptKind::PathMap => path_maps.push(val),
                                OptKind::JsonOut => json_out = Some(val),
                                OptKind::Help
                                | OptKind::Jsonl
                                | OptKind::NoCheckInit
                                | OptKind::JsonCompact => {}
                            }
                        } else {
                            if let Some(v) = eq_val {
                                let label = if kind == OptKind::Help {
                                    "-h/--help"
                                } else {
                                    kind.canonical()
                                };
                                return DispatchDecision::Error(format!(
                                    "argument {label}: ignored explicit argument '{v}'"
                                ));
                            }
                            if kind == OptKind::Help {
                                return DispatchDecision::Help;
                            }
                            match kind {
                                OptKind::Jsonl => jsonl = true,
                                OptKind::NoCheckInit => check_init = false,
                                OptKind::JsonCompact => json_compact = true,
                                OptKind::Help
                                | OptKind::Lcov
                                | OptKind::SrcRoot
                                | OptKind::PathMap
                                | OptKind::JsonOut => {}
                            }
                        }
                        i += 1;
                        continue;
                    }
                }
            }

            // Positional argument.
            if spec.is_none() {
                spec = Some(tok.clone());
            } else if obs.is_none() {
                obs = Some(tok.clone());
            } else if !traces_closed {
                traces.push(tok.clone());
            } else {
                unrecognized.push(tok.clone());
            }
            i += 1;
        }

        if !unrecognized.is_empty() {
            return DispatchDecision::Unrecognized(unrecognized.join(" "));
        }

        let mut missing = Vec::new();
        if spec.is_none() {
            missing.push("SPEC");
        }
        if obs.is_none() {
            missing.push("OBS");
        }
        if traces.is_empty() {
            missing.push("TRACE");
        }
        if lcovs.is_empty() {
            missing.push("--lcov");
        }
        if !missing.is_empty() {
            return DispatchDecision::Error(format!(
                "the following arguments are required: {}",
                missing.join(", ")
            ));
        }

        match (spec, obs) {
            (Some(spec), Some(obs)) => DispatchDecision::Run(CliArgs {
                spec,
                obs,
                traces,
                lcovs,
                src_root,
                path_maps,
                jsonl,
                check_init,
                json_out,
                json_compact,
            }),
            _ => DispatchDecision::Error(
                "the following arguments are required: SPEC, OBS, TRACE".to_owned(),
            ),
        }
    }

    fn parse_lcov(
        &self,
        text: &str,
        name: &str,
    ) -> Result<BTreeMap<String, FileCoverage>, AttestError> {
        let text = text.strip_prefix('\u{feff}').unwrap_or(text);
        let mut out: BTreeMap<String, FileCoverage> = BTreeMap::new();
        let mut sf: Option<String> = None;
        let mut rec: Option<FileCoverage> = None;
        let mut counts: BTreeMap<String, u128> = BTreeMap::new();
        let mut fn_declared: BTreeMap<String, u64> = BTreeMap::new();
        let mut fn_pairs: BTreeSet<(String, u64)> = BTreeSet::new();
        let mut fnda: BTreeMap<String, u128> = BTreeMap::new();
        let mut fnl: BTreeMap<String, u64> = BTreeMap::new();
        let mut fna_seen = false;
        let mut records = 0usize;

        for (idx0, raw) in text.split('\n').enumerate() {
            let ln_no = idx0 + 1;
            let line = py_strip(raw);
            let where_str = format!("{name}:{ln_no}");
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            if line == "end_of_record" {
                let (Some(cur_sf), Some(mut cur_rec)) = (sf.take(), rec.take()) else {
                    return Err(AttestError::new(format!(
                        "{where_str}: `end_of_record` outside an `SF:` record"
                    )));
                };
                let n_lines = cur_rec.lines.len() as u128;
                let n_hit = cur_rec.lines.values().filter(|&&h| h > 0).count() as u128;
                if let Some(&lf) = counts.get("LF") {
                    if lf != n_lines {
                        return Err(AttestError::new(format!(
                            "{where_str}: LF:{lf} but the record has {n_lines} DA line(s) ({cur_sf})"
                        )));
                    }
                }
                if let Some(&lh) = counts.get("LH") {
                    if lh != n_hit {
                        return Err(AttestError::new(format!(
                            "{where_str}: LH:{lh} but {n_hit} DA line(s) have hits ({cur_sf})"
                        )));
                    }
                }
                if fnl.is_empty() && !fna_seen {
                    if let Some(&fnf) = counts.get("FNF") {
                        if fnf != fn_pairs.len() as u128 {
                            return Err(AttestError::new(format!(
                                "{where_str}: FNF:{fnf} but the record declares {} function(s) ({cur_sf})",
                                fn_pairs.len()
                            )));
                        }
                    }
                    let unique_names = fn_pairs.len() == fn_declared.len();
                    if unique_names {
                        if let Some(&fnh) = counts.get("FNH") {
                            let hit_fns = fn_declared
                                .keys()
                                .filter(|f| fnda.get(f.as_str()).copied().unwrap_or(0) > 0)
                                .count() as u128;
                            if fnh != hit_fns {
                                return Err(AttestError::new(format!(
                                    "{where_str}: FNH:{fnh} does not match the FNDA hits ({cur_sf})"
                                )));
                            }
                        }
                    }
                } else if let (Some(&fnf), Some(&fnh)) = (counts.get("FNF"), counts.get("FNH")) {
                    if fnh > fnf {
                        return Err(AttestError::new(format!(
                            "{where_str}: FNH:{fnh} > FNF:{fnf} ({cur_sf})"
                        )));
                    }
                }
                if let (Some(&brf), Some(&brh)) = (counts.get("BRF"), counts.get("BRH")) {
                    if brh > brf {
                        return Err(AttestError::new(format!(
                            "{where_str}: BRH:{brh} > BRF:{brf} ({cur_sf})"
                        )));
                    }
                }
                for (fname, start) in std::mem::take(&mut fn_pairs) {
                    cur_rec.functions.entry(fname).or_default().insert(start);
                }
                for fname in fn_declared.keys() {
                    let h = fnda.get(fname).copied().unwrap_or(0);
                    let entry = cur_rec.function_hits.entry(fname.clone()).or_insert(0);
                    add_hits(entry, h, &where_str)?;
                }
                let entry = out.entry(cur_sf).or_default();
                merge_file_coverage(entry, &cur_rec, &where_str)?;
                records += 1;
                counts.clear();
                fn_declared.clear();
                fnda.clear();
                fnl.clear();
                fna_seen = false;
                continue;
            }

            let Some((key, val)) = line.split_once(':') else {
                let preview: String = line.chars().take(60).collect();
                return Err(AttestError::new(format!(
                    "{where_str}: unknown LCOV record {:?}",
                    printable(&preview)
                )));
            };
            if !LCOV_KEYS.contains(&key) {
                let preview: String = line.chars().take(60).collect();
                return Err(AttestError::new(format!(
                    "{where_str}: unknown LCOV record {:?}",
                    printable(&preview)
                )));
            }
            if key == "VER" {
                continue;
            }
            if key == "TN" {
                if sf.is_some() {
                    return Err(AttestError::new(format!(
                        "{where_str}: `{key}:` inside an `SF:` record"
                    )));
                }
                continue;
            }
            if key == "SF" {
                if let Some(prev_sf) = &sf {
                    return Err(AttestError::new(format!(
                        "{where_str}: `SF:` before `end_of_record` of {prev_sf:?} (truncated record)"
                    )));
                }
                let path = py_strip(val);
                if path.is_empty() || !path.chars().all(is_py_printable) {
                    return Err(AttestError::new(format!(
                        "{where_str}: empty or non-printable `SF:` path"
                    )));
                }
                sf = Some(path.to_owned());
                rec = Some(FileCoverage::default());
                counts.clear();
                fn_declared.clear();
                fn_pairs.clear();
                fnda.clear();
                fnl.clear();
                fna_seen = false;
                continue;
            }

            let Some(cur_rec) = rec.as_mut() else {
                return Err(AttestError::new(format!(
                    "{where_str}: `{key}:` outside an `SF:` record"
                )));
            };

            match key {
                "DA" => {
                    let parts: Vec<&str> = val.split(',').collect();
                    if parts.len() != 2 && parts.len() != 3 {
                        return Err(AttestError::new(format!(
                            "{where_str}: malformed `DA:` record {val:?} (expected line,hits[,checksum])"
                        )));
                    }
                    let ln = parse_pos(parts[0], "DA line", &where_str)?;
                    let hits = parse_uint(parts[1], "DA hit count", &where_str)?;
                    let entry = cur_rec.lines.entry(ln).or_insert(0);
                    add_hits(entry, hits, &where_str)?;
                }
                "FN" => {
                    let parts: Vec<&str> = val.splitn(3, ',').collect();
                    let (start, fname_raw) = if parts.len() == 3 && is_ascii_uint(parts[1]) {
                        let start = parse_pos(parts[0], "FN line", &where_str)?;
                        let end = parse_pos(parts[1], "FN end line", &where_str)?;
                        if end < start {
                            return Err(AttestError::new(format!(
                                "{where_str}: `FN:` end line {end} is before its start line {start}"
                            )));
                        }
                        cur_rec.referenced_lines.insert(end);
                        (start, parts[2])
                    } else {
                        let Some((s_part, name_part)) = val.split_once(',') else {
                            return Err(AttestError::new(format!(
                                "{where_str}: malformed `FN:` record {val:?} (expected line[,end],name)"
                            )));
                        };
                        (parse_pos(s_part, "FN line", &where_str)?, name_part)
                    };
                    let fname = py_strip(fname_raw);
                    if fname.is_empty() {
                        return Err(AttestError::new(format!(
                            "{where_str}: empty function name in `FN:`"
                        )));
                    }
                    fn_declared.insert(fname.to_owned(), start);
                    fn_pairs.insert((fname.to_owned(), start));
                    cur_rec.has_function_records = true;
                }
                "FNDA" => {
                    let Some((h_part, name_part)) = val.split_once(',') else {
                        return Err(AttestError::new(format!(
                            "{where_str}: malformed `FNDA:` record {val:?} (expected hits,name)"
                        )));
                    };
                    let hits = parse_uint(h_part, "FNDA hit count", &where_str)?;
                    let fname = py_strip(name_part);
                    if !fn_declared.contains_key(fname) {
                        return Err(AttestError::new(format!(
                            "{where_str}: `FNDA:` for undeclared function {fname:?} (no preceding `FN:`)"
                        )));
                    }
                    let entry = fnda.entry(fname.to_owned()).or_insert(0);
                    add_hits(entry, hits, &where_str)?;
                }
                "FNL" => {
                    let parts: Vec<&str> = val.split(',').collect();
                    if parts.len() != 2 && parts.len() != 3 {
                        return Err(AttestError::new(format!(
                            "{where_str}: malformed `FNL:` record {val:?} (expected index,line[,end])"
                        )));
                    }
                    let fidx = py_strip(parts[0]);
                    parse_uint(fidx, "FNL index", &where_str)?;
                    if fnl.contains_key(fidx) {
                        return Err(AttestError::new(format!(
                            "{where_str}: duplicate `FNL:` index {fidx}"
                        )));
                    }
                    let start = parse_pos(parts[1], "FNL line", &where_str)?;
                    // Record every FNL start line immediately for stale-coverage checks (Codex #4).
                    cur_rec.referenced_lines.insert(start);
                    if parts.len() == 3 {
                        let end = parse_pos(parts[2], "FNL end line", &where_str)?;
                        if end < start {
                            return Err(AttestError::new(format!(
                                "{where_str}: `FNL:` end line {end} is before its start line {start}"
                            )));
                        }
                        cur_rec.referenced_lines.insert(end);
                    }
                    fnl.insert(fidx.to_owned(), start);
                    cur_rec.has_function_records = true;
                }
                "FNA" => {
                    let parts: Vec<&str> = val.splitn(3, ',').collect();
                    if parts.len() != 3 {
                        return Err(AttestError::new(format!(
                            "{where_str}: malformed `FNA:` record {val:?} (expected index,hits,name)"
                        )));
                    }
                    let fidx = py_strip(parts[0]);
                    let Some(&start) = fnl.get(fidx) else {
                        return Err(AttestError::new(format!(
                            "{where_str}: `FNA:` for undeclared index {fidx:?} (no preceding `FNL:`)"
                        )));
                    };
                    let hits = parse_uint(parts[1], "FNA hit count", &where_str)?;
                    let fname = py_strip(parts[2]);
                    if fname.is_empty() {
                        return Err(AttestError::new(format!(
                            "{where_str}: empty function name in `FNA:`"
                        )));
                    }
                    fna_seen = true;
                    cur_rec
                        .functions
                        .entry(fname.to_owned())
                        .or_default()
                        .insert(start);
                    let entry = cur_rec.function_hits.entry(fname.to_owned()).or_insert(0);
                    add_hits(entry, hits, &where_str)?;
                }
                "BRDA" => {
                    let parts: Vec<&str> = val.split(',').collect();
                    if parts.len() < 4 {
                        return Err(AttestError::new(format!(
                            "{where_str}: malformed `BRDA:` record {val:?} (expected line,block,branch,taken)"
                        )));
                    }
                    cur_rec
                        .referenced_lines
                        .insert(parse_pos(parts[0], "BRDA line", &where_str)?);
                    let blk = py_strip(parts[1]);
                    parse_uint(blk.strip_prefix('e').unwrap_or(blk), "BRDA block", &where_str)?;
                    let branch_id = parts[2..parts.len() - 1].join(",");
                    if py_strip(&branch_id).is_empty() {
                        return Err(AttestError::new(format!(
                            "{where_str}: empty BRDA branch id"
                        )));
                    }
                    let taken = py_strip(parts[parts.len() - 1]);
                    if taken != "-" {
                        parse_uint(taken, "BRDA taken count", &where_str)?;
                    }
                }
                "MCDC" => {
                    let parts: Vec<&str> = val.split(',').collect();
                    if parts.len() < 2 {
                        return Err(AttestError::new(format!(
                            "{where_str}: malformed `MCDC:` record {val:?}"
                        )));
                    }
                    cur_rec
                        .referenced_lines
                        .insert(parse_pos(parts[0], "MCDC line", &where_str)?);
                }
                _ => {
                    // LF, LH, FNF, FNH, BRF, BRH
                    if counts.contains_key(key) {
                        return Err(AttestError::new(format!(
                            "{where_str}: duplicate `{key}:` in one record"
                        )));
                    }
                    counts.insert(key.to_owned(), parse_uint(val, key, &where_str)?);
                }
            }
        }

        if let Some(prev_sf) = sf {
            return Err(AttestError::new(format!(
                "{name}: truncated LCOV: record for {prev_sf:?} has no `end_of_record`"
            )));
        }
        if records == 0 {
            return Err(AttestError::new(format!(
                "{name}: no LCOV records (no `SF:` ... `end_of_record`); refusing to attest from empty coverage"
            )));
        }
        Ok(out)
    }

    fn parse_path_map(&self, spec: &str) -> Result<PathMap, AttestError> {
        let Some((from, to)) = spec.split_once('=') else {
            return Err(AttestError::new(format!(
                "--path-map {spec:?}: expected FROM=TO with non-empty FROM and TO"
            )));
        };
        if from.is_empty() || to.is_empty() {
            return Err(AttestError::new(format!(
                "--path-map {spec:?}: expected FROM=TO with non-empty FROM and TO"
            )));
        }
        Ok(PathMap {
            from: from.to_owned(),
            to: to.to_owned(),
        })
    }

    fn apply_path_map(&self, sf: &str, path_maps: &[PathMap]) -> String {
        for pm in path_maps {
            let f = pm.from.trim_end_matches(['/', '\\']);
            if f.is_empty() {
                if sf.starts_with(['/', '\\']) {
                    return format!(
                        "{}/{}",
                        pm.to.trim_end_matches(['/', '\\']),
                        sf.trim_start_matches(['/', '\\'])
                    );
                }
                continue;
            }
            if sf == f || sf == pm.from {
                return pm.to.clone();
            }
            if sf.starts_with(f) {
                let rest = &sf[f.len()..];
                if rest.starts_with(['/', '\\']) {
                    return format!("{}{rest}", pm.to.trim_end_matches(['/', '\\']));
                }
            }
        }
        sf.to_owned()
    }

    fn parse_src_entry(&self, entry: &str, action: &str) -> Result<SrcLocation, AttestError> {
        if entry.contains("://") {
            return Ok(SrcLocation {
                raw: entry.to_owned(),
                kind: SrcKind::Url,
                path: None,
                line: None,
                name: None,
            });
        }
        let (before, hsep, anchor) = match entry.split_once('#') {
            Some((b, a)) => (b, true, a),
            None => (entry, false, ""),
        };
        let suffix = match_line_suffix(before);
        let check_part = suffix.map_or(before, |(p, _)| p);
        if strip_win_drive(check_part).contains(':') {
            return Err(AttestError::new(format!(
                "action `{action}`: `src: {entry}`: malformed location (use `path`, `path:LINE[:COL]`, `path#@NAME` or `path#fn:NAME`)"
            )));
        }
        let (path, line) = if let Some((p, digits)) = suffix {
            if !digits.is_ascii() || digits.len() > MAX_LINE_DIGITS {
                return Err(AttestError::new(format!(
                    "action `{action}`: `src: {entry}`: line number must be ASCII digits (at most {MAX_LINE_DIGITS})"
                )));
            }
            let ln = digits.parse::<u64>().map_err(|_| {
                AttestError::new(format!(
                    "action `{action}`: `src: {entry}`: invalid line number {digits:?}"
                ))
            })?;
            (p, Some(ln))
        } else {
            (before, None)
        };
        if path.is_empty() {
            return Err(AttestError::new(format!(
                "action `{action}`: `src: {entry}` has an empty path"
            )));
        }
        if hsep {
            if line.is_some() {
                return Err(AttestError::new(format!(
                    "action `{action}`: `src: {entry}` combines `:LINE` with `#{anchor}`; use one of them"
                )));
            }
            if let Some(nm) = anchor.strip_prefix('@') {
                if !is_valid_anchor_name(nm) {
                    return Err(AttestError::new(format!(
                        "action `{action}`: `src: {entry}`: anchor name {nm:?} must be a (dotted) identifier"
                    )));
                }
                return Ok(SrcLocation {
                    raw: entry.to_owned(),
                    kind: SrcKind::Anchor,
                    path: Some(path.to_owned()),
                    line: None,
                    name: Some(nm.to_owned()),
                });
            }
            if let Some(raw_fn) = anchor.strip_prefix("fn:") {
                let fn_name = py_strip(raw_fn);
                if !fn_name.is_empty() {
                    return Ok(SrcLocation {
                        raw: entry.to_owned(),
                        kind: SrcKind::Function,
                        path: Some(path.to_owned()),
                        line: None,
                        name: Some(fn_name.to_owned()),
                    });
                }
            }
            return Err(AttestError::new(format!(
                "action `{action}`: `src: {entry}`: unsupported anchor `#{anchor}` for attestation (use `path:LINE`, `path#@NAME` with a `xiryu-anchor: NAME` marker, or `path#fn:NAME`)"
            )));
        }
        if let Some(ln) = line {
            if ln < 1 {
                return Err(AttestError::new(format!(
                    "action `{action}`: `src: {entry}`: line must be >= 1"
                )));
            }
            return Ok(SrcLocation {
                raw: entry.to_owned(),
                kind: SrcKind::Line,
                path: Some(path.to_owned()),
                line: Some(ln),
                name: None,
            });
        }
        Ok(SrcLocation {
            raw: entry.to_owned(),
            kind: SrcKind::PathOnly,
            path: Some(path.to_owned()),
            line: None,
            name: None,
        })
    }

    fn merge_coverage(
        &self,
        parsed: &[(String, BTreeMap<String, FileCoverage>)],
        src_root: Option<&Path>,
        path_maps: &[PathMap],
        fs: &dyn SourceFs,
    ) -> Result<BTreeMap<PathBuf, FileCoverage>, AttestError> {
        let mut merged: BTreeMap<PathBuf, FileCoverage> = BTreeMap::new();
        for (name, files) in parsed {
            for (sf, cov) in files {
                let mapped = self.apply_path_map(sf, path_maps);
                let full = if Path::new(&mapped).is_absolute() {
                    PathBuf::from(mapped)
                } else {
                    let Some(root) = src_root else {
                        return Err(AttestError::new(format!(
                            "{name}: LCOV path {sf:?} is relative; pass --src-root DIR (the directory it is relative to)"
                        )));
                    };
                    root.join(mapped)
                };
                let key = fs.canonicalize(&full)?;
                let entry = merged.entry(key).or_default();
                merge_file_coverage(entry, cov, name)?;
            }
        }
        Ok(merged)
    }

    fn check_explanation_rule(
        &self,
        traces: &[TraceObsCheck],
        action_names: &[String],
    ) -> Result<(), AttestError> {
        let names: BTreeSet<&str> = action_names.iter().map(String::as_str).collect();
        let mut unlabelled_ok: BTreeSet<&str> = names.clone();
        unlabelled_ok.insert(STUTTER_LABEL);
        if names.is_empty() {
            unlabelled_ok.insert(TRANS_LABEL);
        }

        for tr in traces {
            for (t, info) in tr.steps.iter().enumerate() {
                let where_str = format!("{} step {t}", tr.trace);
                if info.index != t {
                    return Err(AttestError::new(format!(
                        "trace attest: {where_str}: the trace refine report has no internal-name field for this step (no verdict)"
                    )));
                }
                let labels = &info.internal_explanations;
                let sorted_dedup = labels.windows(2).all(|w| w[0] < w[1]);
                if !sorted_dedup {
                    return Err(AttestError::new(format!(
                        "trace attest: {where_str}: the trace refine report has no explanations for this step of a conforming trace (no verdict)"
                    )));
                }
                let act = info.internal_action.as_deref();
                let cert = info.internal_certain_label.as_deref();
                let ok = if t == 0 {
                    act.is_none()
                        && info.outcome == Outcome::Applied
                        && labels.is_empty()
                        && cert.is_none()
                } else if info.outcome == Outcome::Rejected {
                    act.is_some_and(|a| names.contains(a))
                        && labels.len() == 1
                        && labels[0] == REJECTED_LABEL
                        && cert == Some(REJECTED_LABEL)
                } else if info.outcome == Outcome::Applied {
                    if let Some(a) = act {
                        names.contains(a)
                            && labels.len() == 1
                            && labels[0] == a
                            && cert == Some(a)
                    } else {
                        let expected_cert = if labels.len() == 1 {
                            Some(labels[0].as_str())
                        } else {
                            None
                        };
                        let stutter_ok = !labels.iter().any(|l| l == STUTTER_LABEL)
                            || (t > 0 && info.observed == tr.steps[t - 1].observed);
                        !labels.is_empty()
                            && labels.iter().all(|l| unlabelled_ok.contains(l.as_str()))
                            && cert == expected_cert
                            && stutter_ok
                    }
                } else {
                    false
                };
                if !ok {
                    return Err(AttestError::new(format!(
                        "trace attest: {where_str}: the trace refine report has explanations {labels:?} / certain_label {cert:?} that do not fit the step (action {act:?}, outcome {:?}) (no verdict)",
                        info.outcome.as_str()
                    )));
                }
            }
        }
        Ok(())
    }

    fn scope_contract(&self, report: &TraceAttestReport) -> (String, String) {
        let n = report.refinement.traces.len();
        let these = if n == 1 {
            "this trace".to_owned()
        } else {
            format!("these {n} traces")
        };
        match report.status {
            AttestStatus::Attested => (
                format!(
                    "every spec action explaining a step of {these} (conforming) has each checked `#: src:` location executed (LCOV hits > 0) in the supplied coverage, not a proof"
                ),
                UNMODELED_RUN.to_owned(),
            ),
            AttestStatus::UnattestedSourceExecution => {
                if report.reason_code == Some(AttestReason::NoFiredAction) {
                    (
                        format!(
                            "not a proof (not attested): no step of {these} is explained by a spec action, so no source execution can be attested"
                        ),
                        "everything about source execution".to_owned(),
                    )
                } else {
                    let k = report.unattested_actions.as_deref().map_or(0, <[String]>::len);
                    let verb = if n == 1 { "is" } else { "are" };
                    (
                        format!(
                            "not a proof (not attested): {k} fired action(s) lack executed source evidence, so {these} {verb} not shown to exercise the annotated production code"
                        ),
                        UNMODELED_RUN.to_owned(),
                    )
                }
            }
            AttestStatus::RefinementViolated | AttestStatus::InvalidTrace => (
                format!(
                    "not a proof: some trace does not refine the spec ({}), source execution not judged",
                    report.status.as_str()
                ),
                "everything about source execution".to_owned(),
            ),
        }
    }


    fn attest(
        &self,
        req: &AttestRequest,
        fs: &dyn SourceFs,
        refine_port: &dyn TraceRefinePort,
    ) -> Result<TraceAttestReport, AttestError> {
        self.attest_with_sources(req, fs, refine_port)
            .map(|(report, _)| report)
    }

    fn run_cli(
        &self,
        args: &CliArgs,
        coverage: &dyn CoverageReader,
        fs: &dyn SourceFs,
        refine_port: &dyn TraceRefinePort,
        sink: &dyn AttestSink,
    ) -> Result<u8, AttestError> {
        let mut all_inputs: Vec<&str> = Vec::with_capacity(2 + args.traces.len() + args.lcovs.len());
        all_inputs.push(args.spec.as_str());
        all_inputs.push(args.obs.as_str());
        for t in &args.traces {
            all_inputs.push(t.as_str());
        }
        for c in &args.lcovs {
            all_inputs.push(c.as_str());
        }

        // Must run before reading inputs, calling refine_port, or writing any file.
        sink.check_output_path(args.json_out.as_deref(), &all_inputs)?;

        let stdin_count = all_inputs.iter().filter(|a| is_stdin_target(a)).count();
        if stdin_count > 1 {
            return Err(AttestError::new(
                "at most one of SPEC, OBS, TRACE and --lcov may read stdin",
            ));
        }
        if is_stdin_target(&args.spec) || is_stdin_target(&args.obs) {
            return Err(AttestError::new(
                "SPEC and OBS must be files (only TRACE or --lcov may be '-')",
            ));
        }

        let mut path_maps = Vec::with_capacity(args.path_maps.len());
        for pm in &args.path_maps {
            path_maps.push(self.parse_path_map(pm)?);
        }

        let src_root = match &args.src_root {
            Some(r) => {
                let p = PathBuf::from(r);
                if !fs.is_dir(&p) {
                    return Err(AttestError::new(format!(
                        "--src-root {r:?} is not a directory"
                    )));
                }
                Some(p)
            }
            None => None,
        };

        let read_utf8_file = |raw: &str| -> Result<String, AttestError> {
            let bytes = fs.read_bytes(Path::new(raw))?;
            String::from_utf8(bytes).map_err(|e| {
                AttestError::new(format!("cannot decode {raw:?} as UTF-8: {e}"))
            })
        };

        let spec_path = Path::new(&args.spec);
        let spec_text = read_utf8_file(&args.spec)?;
        let (base_dir, source_name) = fs.include_base(spec_path);
        let obs_text = read_utf8_file(&args.obs)?;

        let mut traces = Vec::with_capacity(args.traces.len());
        for t in &args.traces {
            if t == "-" {
                traces.push(crate::trace_refine_spec::TraceInput {
                    name: "<stdin>".to_owned(),
                    text: fs.read_stdin_utf8("trace")?,
                });
            } else {
                traces.push(crate::trace_refine_spec::TraceInput {
                    name: t.clone(),
                    text: read_utf8_file(t)?,
                });
            }
        }

        let mut lcovs = Vec::with_capacity(args.lcovs.len());
        for c in &args.lcovs {
            lcovs.push(coverage.read_lcov(c)?);
        }

        let req = AttestRequest {
            spec_text,
            obs_text,
            traces,
            lcovs,
            base_dir,
            source_name,
            obs_name: args.obs.clone(),
            jsonl: args.jsonl,
            check_init: args.check_init,
            src_root,
            path_maps,
        };

        let (report, src_protected) = self.attest_with_sources(&req, fs, refine_port)?;
        if let Some(out) = args.json_out.as_deref() {
            if out != "-" {
                let mut all_protected: Vec<&str> =
                    Vec::with_capacity(all_inputs.len() + src_protected.len());
                all_protected.extend(all_inputs.iter().copied());
                for s in &src_protected {
                    all_protected.push(s.as_str());
                }
                sink.check_output_path(Some(out), &all_protected)?;
            }
        }
        let indented = format!("{}\n", self.render_json(&report, false));

        if args.json_compact {
            if let Some(out) = args.json_out.as_deref() {
                if out != "-" {
                    sink.write_json_file(out, &indented)?;
                }
            }
            let compact = format!("{}\n", self.render_json(&report, true));
            sink.write_stdout(&compact)?;
        } else if args.json_out.as_deref() == Some("-") {
            sink.write_stdout(&indented)?;
        } else {
            if let Some(out) = args.json_out.as_deref() {
                sink.write_json_file(out, &indented)?;
            }
            sink.write_stdout(&self.format_text_report(&report))?;
        }

        Ok(report.exit_code)
    }

    fn format_text_report(&self, report: &TraceAttestReport) -> String {
        let status = report.status.as_str();
        let n = report.refinement.traces.len();
        let n_lcov = report.lcov.inputs.len();
        let mut lines = Vec::new();
        match report.reason_code {
            Some(reason) => lines.push(format!("[trace] Result: {status} ({})", reason.as_str())),
            None => lines.push(format!("[trace] Result: {status}")),
        }
        let summary_tail = match (&report.actions, &report.unattested_actions) {
            (Some(acts), Some(unatt)) => {
                format!("fired_actions={}, unattested={}", acts.len(), unatt.len())
            }
            _ => "source execution not judged".to_owned(),
        };
        lines.push(format!(
            "[trace] Detail: source-execution attestation ({n} trace{}, {n_lcov} LCOV input{}; dynamic evidence, not a proof), refinement={}, check_init={}, {summary_tail}",
            if n == 1 { "" } else { "s" },
            if n_lcov == 1 { "" } else { "s" },
            report.refinement.status.as_str(),
            if report.check_init { "true" } else { "false" },
        ));
        if matches!(
            report.status,
            AttestStatus::RefinementViolated | AttestStatus::InvalidTrace
        ) {
            for r in &report.refinement.traces {
                if r.status == TraceRefineStatus::Conforms {
                    lines.push(format!("[trace] {}: CONFORMS", printable(&r.trace)));
                } else {
                    let reason_s = r.reason_code.as_deref().unwrap_or("None");
                    let step_s = r
                        .failed_step
                        .map_or_else(|| "None".to_owned(), |s| s.to_string());
                    lines.push(format!(
                        "[trace] {}: {} ({reason_s}) at step {step_s}",
                        printable(&r.trace),
                        r.status.as_str(),
                    ));
                }
            }
        }
        if let Some(acts) = &report.actions {
            for a in acts {
                let mut head = format!(
                    "[trace]   {}: {} ({}, {} step{}",
                    printable(&a.action),
                    a.status.as_str(),
                    a.fired.as_str(),
                    a.steps,
                    if a.steps == 1 { "" } else { "s" },
                );
                if let Some(rc) = a.reason_code {
                    let _ = write!(head, "; {})", rc.as_str());
                } else {
                    head.push(')');
                }
                lines.push(head);
                for loc in &a.locations {
                    if !loc.checked {
                        lines.push(format!(
                            "[trace]     {}: not checked ({})",
                            printable(&loc.src),
                            loc.kind.as_str()
                        ));
                        continue;
                    }
                    let file_disp = loc.file.as_deref().map_or_else(String::new, printable);
                    let at = match loc.line {
                        Some(ln) => format!("{file_disp}:{ln}"),
                        None => file_disp,
                    };
                    let hits = loc
                        .hits
                        .map_or_else(|| "-".to_owned(), |h| h.to_string());
                    lines.push(format!(
                        "[trace]     {} -> {at} hits={hits} {}",
                        printable(&loc.src),
                        loc.result.as_str()
                    ));
                }
            }
        }
        if let Some(unfired) = &report.unfired_actions {
            if !unfired.is_empty() {
                let joined = unfired
                    .iter()
                    .map(|a| printable(a))
                    .collect::<Vec<_>>()
                    .join(", ");
                lines.push(format!("[trace] Not fired (not attested): {joined}"));
            }
        }
        lines.push(format!(
            "[xiryu] Scope: {}; unmodeled: {}",
            report.scope, report.unmodeled
        ));
        let mut out = lines.join("\n");
        out.push('\n');
        out
    }

    fn render_json(&self, report: &TraceAttestReport, compact: bool) -> String {
        let mut w = JsonWriter::new(compact);
        w.out.push('{');
        w.push_nl();
        w.depth += 1;
        let mut first = true;

        w.write_key("schema", &mut first);
        w.write_str_val(&report.schema);

        w.write_key("status", &mut first);
        w.write_str_val(report.status.as_str());

        w.write_key("exit_code", &mut first);
        let _ = write!(w.out, "{}", report.exit_code);

        w.write_key("reason_code", &mut first);
        w.write_opt_str(report.reason_code.map(AttestReason::as_str));

        w.write_key("assurance", &mut first);
        w.write_str_val(&report.assurance);

        w.write_key("check_init", &mut first);
        w.out
            .push_str(if report.check_init { "true" } else { "false" });

        // refinement
        w.write_key("refinement", &mut first);
        w.out.push('{');
        w.push_nl();
        w.depth += 1;
        let mut rf = true;
        w.write_key("status", &mut rf);
        w.write_str_val(report.refinement.status.as_str());
        w.write_key("traces", &mut rf);
        if report.refinement.traces.is_empty() {
            w.out.push_str("[]");
        } else {
            w.out.push('[');
            w.push_nl();
            w.depth += 1;
            for (i, tr) in report.refinement.traces.iter().enumerate() {
                if i > 0 {
                    w.out.push(',');
                    w.push_nl();
                }
                w.push_indent();
                w.out.push('{');
                w.push_nl();
                w.depth += 1;
                let mut tf = true;
                w.write_key("trace", &mut tf);
                w.write_str_val(&tr.trace);
                w.write_key("status", &mut tf);
                w.write_str_val(tr.status.as_str());
                w.write_key("reason_code", &mut tf);
                w.write_opt_str(tr.reason_code.as_deref());
                w.write_key("failed_step", &mut tf);
                w.write_opt_usize(tr.failed_step);
                w.push_nl();
                w.depth -= 1;
                w.push_indent();
                w.out.push('}');
            }
            w.push_nl();
            w.depth -= 1;
            w.push_indent();
            w.out.push(']');
        }
        w.push_nl();
        w.depth -= 1;
        w.push_indent();
        w.out.push('}');

        // lcov
        w.write_key("lcov", &mut first);
        w.out.push('{');
        w.push_nl();
        w.depth += 1;
        let mut lf = true;
        w.write_key("inputs", &mut lf);
        w.write_str_array(&report.lcov.inputs);
        w.write_key("source_files", &mut lf);
        let _ = write!(w.out, "{}", report.lcov.source_files);
        w.write_key("src_root", &mut lf);
        w.write_opt_str(report.lcov.src_root.as_deref());
        w.write_key("path_map", &mut lf);
        w.write_pair_array(&report.lcov.path_map);
        w.write_key("hits", &mut lf);
        w.write_str_val(&report.lcov.hits);
        w.push_nl();
        w.depth -= 1;
        w.push_indent();
        w.out.push('}');

        // actions
        w.write_key("actions", &mut first);
        match &report.actions {
            None => w.out.push_str("null"),
            Some(acts) if acts.is_empty() => w.out.push_str("[]"),
            Some(acts) => {
                w.out.push('[');
                w.push_nl();
                w.depth += 1;
                for (i, a) in acts.iter().enumerate() {
                    if i > 0 {
                        w.out.push(',');
                        w.push_nl();
                    }
                    w.push_indent();
                    w.out.push('{');
                    w.push_nl();
                    w.depth += 1;
                    let mut af = true;
                    w.write_key("action", &mut af);
                    w.write_str_val(&a.action);
                    w.write_key("fired", &mut af);
                    w.write_str_val(a.fired.as_str());
                    w.write_key("steps", &mut af);
                    let _ = write!(w.out, "{}", a.steps);
                    w.write_key("at", &mut af);
                    if a.at.is_empty() {
                        w.out.push_str("[]");
                    } else {
                        w.out.push('[');
                        w.push_nl();
                        w.depth += 1;
                        for (j, occ) in a.at.iter().enumerate() {
                            if j > 0 {
                                w.out.push(',');
                                w.push_nl();
                            }
                            w.push_indent();
                            w.out.push('{');
                            w.push_nl();
                            w.depth += 1;
                            let mut of = true;
                            w.write_key("trace", &mut of);
                            w.write_str_val(&occ.trace);
                            w.write_key("step", &mut of);
                            let _ = write!(w.out, "{}", occ.step);
                            w.push_nl();
                            w.depth -= 1;
                            w.push_indent();
                            w.out.push('}');
                        }
                        w.push_nl();
                        w.depth -= 1;
                        w.push_indent();
                        w.out.push(']');
                    }
                    w.write_key("status", &mut af);
                    w.write_str_val(a.status.as_str());
                    w.write_key("reason_code", &mut af);
                    w.write_opt_str(a.reason_code.map(ActionReason::as_str));
                    w.write_key("locations", &mut af);
                    if a.locations.is_empty() {
                        w.out.push_str("[]");
                    } else {
                        w.out.push('[');
                        w.push_nl();
                        w.depth += 1;
                        for (j, loc) in a.locations.iter().enumerate() {
                            if j > 0 {
                                w.out.push(',');
                                w.push_nl();
                            }
                            w.push_indent();
                            w.out.push('{');
                            w.push_nl();
                            w.depth += 1;
                            let mut locf = true;
                            w.write_key("src", &mut locf);
                            w.write_str_val(&loc.src);
                            w.write_key("kind", &mut locf);
                            w.write_str_val(loc.kind.as_str());
                            w.write_key("checked", &mut locf);
                            w.out.push_str(if loc.checked { "true" } else { "false" });
                            w.write_key("file", &mut locf);
                            w.write_opt_str(loc.file.as_deref());
                            w.write_key("line", &mut locf);
                            w.write_opt_u64(loc.line);
                            w.write_key("function", &mut locf);
                            w.write_opt_str(loc.function.as_deref());
                            w.write_key("anchor", &mut locf);
                            w.write_opt_str(loc.anchor.as_deref());
                            w.write_key("hits", &mut locf);
                            w.write_opt_u128(loc.hits);
                            w.write_key("result", &mut locf);
                            w.write_str_val(loc.result.as_str());
                            w.push_nl();
                            w.depth -= 1;
                            w.push_indent();
                            w.out.push('}');
                        }
                        w.push_nl();
                        w.depth -= 1;
                        w.push_indent();
                        w.out.push(']');
                    }
                    w.push_nl();
                    w.depth -= 1;
                    w.push_indent();
                    w.out.push('}');
                }
                w.push_nl();
                w.depth -= 1;
                w.push_indent();
                w.out.push(']');
            }
        }

        w.write_key("unattested_actions", &mut first);
        w.write_opt_str_array(report.unattested_actions.as_deref());

        w.write_key("unfired_actions", &mut first);
        w.write_opt_str_array(report.unfired_actions.as_deref());

        w.write_key("scope", &mut first);
        w.write_str_val(&report.scope);

        w.write_key("unmodeled", &mut first);
        w.write_str_val(&report.unmodeled);

        w.push_nl();
        w.depth -= 1;
        w.push_indent();
        w.out.push('}');
        w.out
    }
}
