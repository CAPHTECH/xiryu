//! Reading a trace for `xiryu trace check` (Issue #137 P4b): the JSON, JSON-lines and `--from-cex`
//! counterexample forms, the public-to-internal name conversion of map cells and indexed actions, and
//! the typed states of the trace. A port of the input half of `xiryu-forge/trace_check.py`; every
//! message and the order in which problems are found are the Python checker's.

use std::collections::{BTreeSet, HashMap, HashSet};

use xiryu_decl_ir::expr::split_spec_lines;

use crate::annotations::AnnotationError;
use crate::cnf::{DeclKind, Mode, Spec, Val};
use crate::py_text::{py_decimal, py_isspace, py_strip, PyInt};
use crate::trace_json::{code_points, int_str, jrepr, loads, PyVal};

/// `agent_output.DIFF_LEGEND` / `NO_CHANGE`: the diff form of `check` counterexamples.
pub const DIFF_LEGEND: &str = crate::cli::agent::DIFF_LEGEND;
pub const NO_CHANGE: &str = "(no change)";

/// An error of the check, before it is put in public names.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TraceFault {
    /// `runner.XiryuError`: publicized when the spec has maps or indexed actions.
    Msg(String),
    /// `_InternalNameError`: an internal name the trace wrote, reported as written.
    InternalName(String),
    /// An exception `run_fail_closed` turns into an internal error (never publicized).
    Fail(String),
    Annotation(AnnotationError),
}

pub type R<T> = Result<T, TraceFault>;
use TraceFault as E;

pub fn msg<T>(m: impl Into<String>) -> R<T> {
    Err(E::Msg(m.into()))
}

pub struct RawStep {
    pub state: Vec<(String, PyVal)>,
    pub action: Option<String>,
}

pub struct ParsedTrace {
    pub steps: Vec<RawStep>,
    pub loop_start: Option<PyInt>,
}

/// `", ".join(sorted(names))`, or `None` for no names. Emptiness is decided on the collection, never on the
/// joined text: `{""}` joins to `""` but is one (empty) name, which Python reports (Codex review of #148).
/// Sorted as Python sorts `str` (by code point of the string the J-text stands for).
fn sorted_names<'a>(names: impl Iterator<Item = &'a str>) -> Option<String> {
    let mut v: Vec<&str> = names.collect::<BTreeSet<_>>().into_iter().collect();
    v.sort_by_cached_key(|n| code_points(n));
    (!v.is_empty()).then(|| v.join(", "))
}

fn extra_keys(obj: &[(String, PyVal)], allowed: &[&str]) -> Option<String> {
    sorted_names(obj.iter().map(|(k, _)| k.as_str()).filter(|k| !allowed.contains(k)))
}

fn parse_strict_json(text: &str, ctx: &str) -> R<PyVal> {
    loads(text).map_err(|e| E::Msg(e.message(ctx)))
}

fn require_strict_int(v: &PyVal, ctx: &str) -> R<PyInt> {
    match v {
        PyVal::Int(n) => Ok(n.clone()),
        other => msg(format!("{ctx}: expected integer, got {}", other.type_name())),
    }
}

fn parse_action_field(obj: &PyVal, idx: usize, ctx: &str) -> R<Option<String>> {
    match obj.get("action") {
        None | Some(PyVal::Null) => Ok(None),
        Some(PyVal::Str(_)) if idx == 0 => msg(format!("{ctx}: step 0 must not specify an `action`")),
        Some(PyVal::Str(s)) => Ok(Some(s.clone())),
        Some(_) => msg(format!("{ctx}: step {idx} `action` must be a string or null")),
    }
}

fn dict_items(v: &PyVal) -> Option<&Vec<(String, PyVal)>> {
    match v {
        PyVal::Dict(items) => Some(items),
        _ => None,
    }
}

/// Move the `state` object out of a step record that was checked to have one (instead of a clone: a
/// derived clone recurses once per nesting level of the values, and the state is never needed twice).
fn take_state(record: &mut PyVal) -> Vec<(String, PyVal)> {
    if let PyVal::Dict(items) = record {
        if let Some((_, PyVal::Dict(state))) = items.iter_mut().find(|(k, _)| k == "state") {
            return std::mem::take(state);
        }
    }
    Vec::new()
}

pub fn parse_json_trace(text: &str) -> R<ParsedTrace> {
    let mut doc = parse_strict_json(text, "trace JSON")?;
    let Some(top) = dict_items(&doc) else {
        return msg("trace JSON: top-level value must be an object");
    };
    if let Some(extra) = extra_keys(top, &["steps", "loop_start"]) {
        return msg(format!("trace JSON: unknown top-level key(s) {extra}"));
    }
    let Some(PyVal::List(raw_steps)) = doc.get("steps") else {
        return msg("trace JSON: `steps` must be a non-empty list");
    };
    if raw_steps.is_empty() {
        return msg("trace JSON: trace must contain at least 1 step");
    }
    let loop_start = match doc.get("loop_start") {
        None | Some(PyVal::Null) => None,
        Some(v) => Some(require_strict_int(v, "trace JSON `loop_start`")?),
    };
    let mut steps = Vec::with_capacity(raw_steps.len());
    for (idx, item) in raw_steps.iter().enumerate() {
        let Some(obj) = dict_items(item) else {
            return msg(format!("trace JSON: step {idx} must be an object"));
        };
        if let Some(extra) = extra_keys(obj, &["state", "action"]) {
            return msg(format!("trace JSON: step {idx} unknown key(s) {extra}"));
        }
        let Some(PyVal::Dict(_)) = item.get("state") else {
            return msg(format!("trace JSON: step {idx} must include a `state` object"));
        };
        let action = parse_action_field(item, idx, "trace JSON")?;
        steps.push(RawStep { state: Vec::new(), action });
    }
    // Every step was checked above to be an object with a `state` object.
    if let PyVal::Dict(items) = &mut doc {
        if let Some((_, PyVal::List(raw_steps))) = items.iter_mut().find(|(k, _)| k == "steps") {
            for (step, item) in steps.iter_mut().zip(raw_steps.iter_mut()) {
                step.state = take_state(item);
            }
        }
    }
    Ok(ParsedTrace { steps, loop_start })
}

pub fn parse_jsonl_trace(text: &str) -> R<ParsedTrace> {
    let non_empty: Vec<(usize, &str)> = text
        .split('\n')
        .enumerate()
        .map(|(i, raw)| (i + 1, raw.strip_suffix('\r').unwrap_or(raw)))
        .filter(|(_, raw)| !py_strip(raw).is_empty())
        .collect();
    if non_empty.is_empty() {
        return msg("trace JSONL: empty trace");
    }
    let mut meta_loop: Option<PyInt> = None;
    let mut step_loop: Option<usize> = None;
    let mut steps: Vec<RawStep> = Vec::new();
    for (pos, (ln_no, raw)) in non_empty.iter().enumerate() {
        let ctx = format!("trace JSONL line {ln_no}");
        let mut obj = parse_strict_json(raw, &ctx)?;
        let Some(items) = dict_items(&obj) else {
            return msg(format!("{ctx}: line must be a JSON object"));
        };
        if let Some(meta) = obj.get("meta") {
            if pos != 0 || items.len() != 1 {
                return msg(format!("{ctx}: `meta` is only allowed as the sole key on the first record"));
            }
            let Some(meta_items) = dict_items(meta) else {
                return msg(format!("{ctx}: `meta` must be an object"));
            };
            if let Some(extra) = extra_keys(meta_items, &["loop_start"]) {
                return msg(format!("{ctx}: unknown `meta` key(s) {extra}"));
            }
            match meta.get("loop_start") {
                None | Some(PyVal::Null) => {}
                Some(v) => meta_loop = Some(require_strict_int(v, &format!("{ctx} `meta.loop_start`"))?),
            }
            continue;
        }
        if let Some(extra) = extra_keys(items, &["state", "action", "loop_start"]) {
            return msg(format!("{ctx}: unknown key(s) {extra}"));
        }
        let Some(PyVal::Dict(_)) = obj.get("state") else {
            return msg(format!("{ctx}: step record must include a `state` object"));
        };
        let step_idx = steps.len();
        let action = parse_action_field(&obj, step_idx, &ctx)?;
        if let Some(ls) = obj.get("loop_start") {
            let PyVal::Bool(b) = ls else {
                return msg(format!("{ctx}: step `loop_start` must be a boolean"));
            };
            if *b {
                if step_loop.is_some() {
                    return msg(format!("{ctx}: duplicate `loop_start: true` step marker"));
                }
                if meta_loop.is_some() {
                    return msg(format!("{ctx}: conflicting `meta.loop_start` and step `loop_start: true`"));
                }
                step_loop = Some(step_idx);
            }
        }
        steps.push(RawStep { state: take_state(&mut obj), action });
    }
    if steps.is_empty() {
        return msg("trace JSONL: trace must contain at least 1 step");
    }
    let loop_start = meta_loop.or_else(|| step_loop.map(usize_int));
    Ok(ParsedTrace { steps, loop_start })
}

fn usize_int(n: usize) -> PyInt {
    let digits = if n == 0 { String::new() } else { n.to_string() };
    PyInt { neg: false, digits }
}

/// The declarations as the `--from-cex` parser reads them (public names, `_public_view`).
pub struct ViewDecl<'a> {
    pub name: String,
    pub kind: DeclKind,
    pub values: &'a [Val],
}

fn kind_str(k: DeclKind) -> &'static str {
    match k {
        DeclKind::Bool => "bool",
        DeclKind::Enum => "enum",
        DeclKind::Int => "int",
    }
}

fn enum_has(values: &[Val], v: &str) -> bool {
    values.iter().any(|x| matches!(x, Val::Enum(s) if s == v))
}

fn int_has(values: &[Val], v: &PyInt) -> bool {
    v.to_i64().is_some_and(|n| values.iter().any(|x| matches!(x, Val::Int(i) if *i == n)))
}

/// `sys.get_int_max_str_digits()` default: `int()` of a longer decimal string raises `ValueError`.
const INT_MAX_STR_DIGITS: usize = 4300;

/// `int(text)` of a decimal literal with `n_digits` digits, as far as its length goes: over the limit it is
/// the `ValueError` that `run_fail_closed` reports (exit 2, no verdict), as for a JSON int (Codex review of
/// #148: `--from-cex` values and step numbers skipped the limit).
pub(crate) fn int_digit_limit(n_digits: usize) -> R<()> {
    if n_digits > INT_MAX_STR_DIGITS {
        return Err(E::Fail(format!(
            "trace check: internal error (ValueError): Exceeds the limit ({INT_MAX_STR_DIGITS} digits) for integer \
             string conversion: value has {n_digits} digits; use sys.set_int_max_str_digits() to increase the limit; \
             no verdict"
        )));
    }
    Ok(())
}

/// `_INT_LITERAL_RE.fullmatch` (`^(?:0|-?[1-9]\d*)$`, Unicode `\d`) and `int()` of it.
pub(crate) fn int_literal(s: &str) -> Option<PyInt> {
    if s == "0" {
        return Some(PyInt { neg: false, digits: String::new() });
    }
    let (neg, body) = match s.strip_prefix('-') {
        Some(b) => (true, b),
        None => (false, s),
    };
    let mut it = body.chars();
    let first = it.next()?;
    if !('1'..='9').contains(&first) {
        return None;
    }
    let mut digits = String::from(first);
    for c in it {
        digits.push(char::from(b'0' + py_decimal(c)? as u8));
    }
    Some(PyInt { neg, digits })
}

fn cex_state(body: &str, decls: &[ViewDecl<'_>], ln: usize) -> R<Vec<(String, PyVal)>> {
    let find = |n: &str| decls.iter().find(|d| d.name == n);
    let s = py_strip(body);
    if s.is_empty() {
        return msg(format!("--from-cex line {ln}: empty step state"));
    }
    let mut state: Vec<(String, PyVal)> = Vec::new();
    if s == "(none)" {
        for d in decls {
            if d.kind != DeclKind::Bool {
                return msg(format!(
                    "--from-cex line {ln}: `(none)` is invalid with {} {}",
                    kind_str(d.kind),
                    jrepr(&d.name)
                ));
            }
            state.push((d.name.clone(), PyVal::Bool(false)));
        }
        return Ok(state);
    }
    let mut seen: HashSet<&str> = HashSet::new();
    for tok in s.split(", ") {
        if tok.is_empty() || tok != py_strip(tok) {
            return msg(format!("--from-cex line {ln}: malformed state token {}", jrepr(tok)));
        }
        if let Some((vname, raw_val)) = tok.split_once("==") {
            if vname.is_empty() || raw_val.contains("==") || raw_val.is_empty() {
                return msg(format!("--from-cex line {ln}: malformed assignment {}", jrepr(tok)));
            }
            let Some(d) = find(vname) else {
                return msg(format!("--from-cex line {ln}: undeclared variable {}", jrepr(vname)));
            };
            if d.kind == DeclKind::Bool {
                return msg(format!("--from-cex line {ln}: bool variable {} must use bare name form", jrepr(vname)));
            }
            if !seen.insert(vname) {
                return msg(format!("--from-cex line {ln}: duplicate variable {}", jrepr(vname)));
            }
            if d.kind == DeclKind::Enum {
                if !enum_has(d.values, raw_val) {
                    return msg(format!(
                        "--from-cex line {ln}: invalid value {} for enum {}",
                        jrepr(raw_val),
                        jrepr(vname)
                    ));
                }
                state.push((vname.to_owned(), PyVal::Str(raw_val.to_owned())));
            } else {
                let Some(iv) = int_literal(raw_val) else {
                    return msg(format!(
                        "--from-cex line {ln}: invalid integer literal {} for {}",
                        jrepr(raw_val),
                        jrepr(vname)
                    ));
                };
                int_digit_limit(iv.digits.len())?;
                if !int_has(d.values, &iv) {
                    return msg(format!("--from-cex line {ln}: out-of-range int {} for {}", int_str(&iv), jrepr(vname)));
                }
                state.push((vname.to_owned(), PyVal::Int(iv)));
            }
        } else {
            match find(tok) {
                Some(d) if d.kind == DeclKind::Bool => {}
                _ => return msg(format!("--from-cex line {ln}: invalid bare bool token {}", jrepr(tok))),
            }
            if !seen.insert(tok) {
                return msg(format!("--from-cex line {ln}: duplicate bool variable {}", jrepr(tok)));
            }
            state.push((tok.to_owned(), PyVal::Bool(true)));
        }
    }
    for d in decls {
        if state.iter().any(|(k, _)| *k == d.name) {
            continue;
        }
        if d.kind == DeclKind::Bool {
            state.push((d.name.clone(), PyVal::Bool(false)));
        } else {
            return msg(format!("--from-cex line {ln}: missing {} variable {}", kind_str(d.kind), jrepr(&d.name)));
        }
    }
    Ok(state)
}

fn cex_diff(prev: &[(String, PyVal)], body: &str, decls: &[ViewDecl<'_>], ln: usize) -> R<Vec<(String, PyVal)>> {
    let find = |n: &str| decls.iter().find(|d| d.name == n);
    let s = py_strip(body);
    let mut state = prev.to_vec();
    if s == NO_CHANGE {
        return Ok(state);
    }
    if s.is_empty() {
        return msg(format!("--from-cex line {ln}: empty diff step"));
    }
    let mut seen: HashSet<&str> = HashSet::new();
    for tok in s.split(", ") {
        if tok.is_empty() || tok != py_strip(tok) {
            return msg(format!("--from-cex line {ln}: malformed diff token {}", jrepr(tok)));
        }
        let (vname, val) = if let Some((vname, raw_val)) = tok.split_once("==") {
            let d = match find(vname) {
                Some(d) if d.kind != DeclKind::Bool && !raw_val.is_empty() && !raw_val.contains("==") => d,
                _ => return msg(format!("--from-cex line {ln}: malformed diff assignment {}", jrepr(tok))),
            };
            if d.kind == DeclKind::Enum {
                if !enum_has(d.values, raw_val) {
                    return msg(format!(
                        "--from-cex line {ln}: invalid value {} for enum {}",
                        jrepr(raw_val),
                        jrepr(vname)
                    ));
                }
                (vname, PyVal::Str(raw_val.to_owned()))
            } else {
                let lit = int_literal(raw_val);
                if let Some(iv) = &lit {
                    int_digit_limit(iv.digits.len())?;
                }
                match lit.filter(|iv| int_has(d.values, iv)) {
                    Some(iv) => (vname, PyVal::Int(iv)),
                    None => {
                        return msg(format!(
                            "--from-cex line {ln}: invalid int value {} for {}",
                            jrepr(raw_val),
                            jrepr(vname)
                        ))
                    }
                }
            }
        } else {
            let vname = tok.strip_prefix('!').unwrap_or(tok);
            match find(vname) {
                Some(d) if d.kind == DeclKind::Bool => {}
                _ => return msg(format!("--from-cex line {ln}: invalid diff bool token {}", jrepr(tok))),
            }
            (vname, PyVal::Bool(!tok.starts_with('!')))
        };
        if !seen.insert(vname) {
            return msg(format!("--from-cex line {ln}: variable {} listed twice in one diff step", jrepr(vname)));
        }
        let slot = state.iter_mut().find(|(k, _)| k == vname).ok_or_else(|| {
            E::Fail(format!("trace check: internal error (KeyError): {}; no verdict", jrepr(vname)))
        })?;
        if slot.1 == val {
            return msg(format!("--from-cex line {ln}: diff token {} does not change {}", jrepr(tok), jrepr(vname)));
        }
        slot.1 = val;
    }
    Ok(state)
}

/// `(0|[1-9]\d*)` at the start of `s` (Unicode `\d`): (`str(int(...))`, rest).
fn step_number(s: &str) -> Option<(String, &str)> {
    if let Some(rest) = s.strip_prefix('0') {
        return Some(("0".to_owned(), rest));
    }
    let first = s.chars().next().filter(|c| ('1'..='9').contains(c))?;
    let mut n = String::from(first);
    let mut end = 1;
    for (i, c) in s[1..].char_indices() {
        match py_decimal(c) {
            Some(d) => {
                n.push(char::from(b'0' + d as u8));
                end = 1 + i + c.len_utf8();
            }
            None => break,
        }
    }
    Some((n, &s[end..]))
}

/// `_CEX_STEP_RE.match(line)`: (`[LOOP START]` present, step number, body).
fn match_cex_step(line: &str) -> Option<(bool, String, &str)> {
    let s = line.trim_start_matches(py_isspace);
    let (tag, rest) = match s.strip_prefix("[LOOP START]") {
        Some(r) if r.starts_with(py_isspace) => (true, r.trim_start_matches(py_isspace)),
        _ => (false, s),
    };
    let (n, rest) = step_number(rest.strip_prefix("Step ")?)?;
    Some((tag, n, rest.strip_prefix(": ")?))
}

/// `_CEX_LASSO_RE.match(line)`: the four step numbers.
fn match_cex_lasso(line: &str) -> Option<[String; 4]> {
    let s = line.trim_start_matches(py_isspace).strip_prefix("---> Step ")?;
    let (a, s) = step_number(s)?;
    let (b, s) = step_number(s.strip_prefix(" equals Step ")?)?;
    let (c, s) = step_number(s.strip_prefix(": Steps ")?)?;
    let (d, s) = step_number(s.strip_prefix("..")?)?;
    let s = s.strip_prefix(" repeat forever (Liveness violated)")?;
    s.chars().all(py_isspace).then_some([a, b, c, d])
}

/// How `check` prints a counterexample around its steps.
pub(crate) struct CexForm {
    pub titles: &'static [&'static str],
    /// Follows the title when later steps list only changes.
    pub legend: &'static str,
    /// May follow `VIOLATION` in the result line.
    pub notes: &'static [&'static str],
    /// Lines that may stand between the result and the title.
    pub after_result: &'static [&'static str],
}

const XRY_CEX: CexForm =
    CexForm { titles: &["Counterexample Trace:"], legend: DIFF_LEGEND, notes: &[], after_result: &[] };

pub fn parse_cex_trace(text: &str, decls: &[ViewDecl<'_>]) -> R<ParsedTrace> {
    parse_cex(text, &XRY_CEX, |prev, diff, body, ln| {
        let state = match prev.filter(|_| diff) {
            Some(p) => cex_diff(&p.state, body, decls, ln)?,
            None => cex_state(body, decls, ln)?,
        };
        Ok(RawStep { state, action: None })
    })
}

/// Read a counterexample. `step` reads the text after `Step N: ` with the previous step, whether the text
/// lists only changes, and the line number.
pub(crate) fn parse_cex(
    text: &str,
    form: &CexForm,
    step: impl Fn(Option<&RawStep>, bool, &str, usize) -> R<RawStep>,
) -> R<ParsedTrace> {
    let mut lines: Vec<String> = split_spec_lines(text, Some("<trace>"))
        .map_err(|e| E::Msg(format!("--from-cex: {}", e.message)))?
        .into_iter()
        .map(|l| l.text)
        .collect();
    if text.ends_with('\n') && lines.len() > 1 && lines.last().is_some_and(String::is_empty) {
        lines.pop();
    }
    let n = lines.len();
    let blank = |i: usize| py_strip(&lines[i]).is_empty();
    let mut idx = 0;
    while idx < n && blank(idx) {
        idx += 1;
    }
    if idx < n && py_strip(&lines[idx]).starts_with("[xiryu]") {
        let res = py_strip(&lines[idx]);
        let note = res.strip_prefix("[xiryu] Result: VIOLATION");
        if !note.is_some_and(|r| r.is_empty() || form.notes.contains(&r)) {
            return msg(format!(
                "--from-cex line {}: expected `[xiryu] Result: VIOLATION`, got {}",
                idx + 1,
                jrepr(res)
            ));
        }
        idx += 1;
        while idx < n && (blank(idx) || form.after_result.iter().any(|p| py_strip(&lines[idx]).starts_with(p))) {
            idx += 1;
        }
    }
    let title = (idx < n).then(|| py_strip(&lines[idx]));
    let diff_form = title.is_some_and(|t| {
        form.titles.iter().any(|f| t.strip_prefix(f).and_then(|r| r.strip_prefix(' ')) == Some(form.legend))
    });
    if !diff_form && !title.is_some_and(|t| form.titles.contains(&t)) {
        return msg(format!(
            "--from-cex line {}: expected `{}`, got {}",
            (idx + 1).min(n.max(1)),
            form.titles.join("` or `"),
            jrepr(title.unwrap_or("<EOF>"))
        ));
    }
    idx += 1;

    let mut steps: Vec<RawStep> = Vec::new();
    let mut seen_loop_start: Option<usize> = None;
    let mut expected = 0usize;
    while idx < n {
        let Some((tag, num, body)) = match_cex_step(&lines[idx]) else {
            break;
        };
        int_digit_limit(num.len())?;
        if num != expected.to_string() {
            return msg(format!("--from-cex line {}: expected Step {expected}, got Step {num}", idx + 1));
        }
        if tag {
            if seen_loop_start.is_some() {
                return msg(format!("--from-cex line {}: duplicate [LOOP START] marker", idx + 1));
            }
            seen_loop_start = Some(expected);
        }
        let next = step(steps.last(), diff_form, body, idx + 1)?;
        steps.push(next);
        expected += 1;
        idx += 1;
    }
    if steps.is_empty() {
        return msg(format!("--from-cex line {}: `{}` contains no steps", idx + 1, form.titles[0]));
    }
    let mut saw_trailer = false;
    if idx < n {
        if let Some([t_last, t_ls1, t_ls2, t_prev]) = match_cex_lasso(&lines[idx]) {
            for t in [&t_last, &t_ls1, &t_ls2, &t_prev] {
                int_digit_limit(t.len())?;
            }
            saw_trailer = true;
            let last = steps.len() - 1;
            let Some(ls) = seen_loop_start else {
                return msg(format!("--from-cex line {}: lasso summary without [LOOP START]", idx + 1));
            };
            let want = [last.to_string(), ls.to_string(), ls.to_string(), last.checked_sub(1).map_or("-1".to_owned(), |p| p.to_string())];
            if [&t_last, &t_ls1, &t_ls2, &t_prev] != [&want[0], &want[1], &want[2], &want[3]] {
                return msg(format!(
                    "--from-cex line {}: inconsistent lasso trailer ({t_last}, {t_ls1}, {t_ls2}, {t_prev}) for Step {ls}..{last}",
                    idx + 1
                ));
            }
            idx += 1;
        }
    }
    if seen_loop_start.is_some() && !saw_trailer {
        return msg(format!("--from-cex line {}: [LOOP START] present without matching lasso trailer", idx + 1));
    }
    while idx < n && blank(idx) {
        idx += 1;
    }
    for prefix in ["[xiryu] Detail:", "[xiryu] Scope:"] {
        if idx < n && py_strip(&lines[idx]).starts_with(prefix) {
            idx += 1;
            while idx < n && blank(idx) {
                idx += 1;
            }
        }
    }
    if idx < n {
        return msg(format!(
            "--from-cex line {}: unexpected trailing line {}",
            idx + 1,
            jrepr(py_strip(&lines[idx]))
        ));
    }
    Ok(ParsedTrace { steps, loop_start: seen_loop_start.map(usize_int) })
}

/// `_to_internal` (Issue #119): the trace's public names of map cells and indexed-action instances
/// become internal; an internal name written in the trace is not a name of the spec.
pub fn to_internal(parsed: ParsedTrace, spec: &Spec) -> R<ParsedTrace> {
    let to_int: HashMap<&str, &str> = spec.public_names.iter().map(|(k, v)| (v.as_str(), k.as_str())).collect();
    let conv = |name: String, what: &str, t: usize| -> R<String> {
        if spec.public_names.contains_key(&name) {
            return Err(E::InternalName(format!("step {t}: undeclared {what} {}", jrepr(&name))));
        }
        Ok(to_int.get(name.as_str()).map_or(name, |s| (*s).to_owned()))
    };
    let mut steps = Vec::with_capacity(parsed.steps.len());
    for (t, st) in parsed.steps.into_iter().enumerate() {
        let mut state = Vec::with_capacity(st.state.len());
        for (k, v) in st.state {
            state.push((conv(k, "variable", t)?, v));
        }
        let action = st.action.map(|a| conv(a, "action", t)).transpose()?;
        steps.push(RawStep { state, action });
    }
    Ok(ParsedTrace { steps, loop_start: parsed.loop_start })
}


/// One state: per declaration, the value's index (bool: 1 true, 0 false; enum / int: into `values`).
pub type State = Vec<u32>;

pub struct Validated {
    pub states: Vec<State>,
    pub actions: Vec<Option<String>>,
    pub loop_start: Option<usize>,
}

pub fn is_ltl(mode: Mode) -> bool {
    matches!(mode, Mode::Ltl | Mode::LtlComplete)
}

pub fn validate_states_and_actions(parsed: &ParsedTrace, spec: &Spec, expect_violation: bool) -> R<Validated> {
    let n_last = parsed.steps.len() - 1;
    let loop_start = match &parsed.loop_start {
        Some(ls) => {
            if !is_ltl(spec.mode) {
                return msg(format!("`loop_start` is invalid in `mode {}`", spec.mode.as_str()));
            }
            match ls.to_i64().filter(|&v| v >= 0 && (v as u64) < n_last as u64) {
                Some(v) => Some(v as usize),
                None => {
                    return msg(format!(
                        "`loop_start` {} out of range (expected 0 <= loop_start < {n_last})",
                        int_str(ls)
                    ))
                }
            }
        }
        None if is_ltl(spec.mode) && expect_violation => {
            return msg(format!("`--expect-violation` in `mode {}` requires `loop_start`", spec.mode.as_str()));
        }
        None => None,
    };
    let decl_idx: HashMap<&str, usize> = spec.decls.iter().enumerate().map(|(i, d)| (d.name.as_str(), i)).collect();
    let action_names: HashSet<&str> = spec.actions.iter().map(|a| a.name.as_str()).collect();
    let mut states = Vec::with_capacity(parsed.steps.len());
    let mut actions = Vec::with_capacity(parsed.steps.len());
    for (t, step) in parsed.steps.iter().enumerate() {
        let keys: HashSet<&str> = step.state.iter().map(|(k, _)| k.as_str()).collect();
        let missing = sorted_names(spec.decls.iter().map(|d| d.name.as_str()).filter(|n| !keys.contains(n)));
        let extra = sorted_names(keys.iter().copied().filter(|k| !decl_idx.contains_key(k)));
        if missing.is_some() || extra.is_some() {
            let mut parts = Vec::new();
            if let Some(missing) = missing {
                parts.push(format!("missing: {missing}"));
            }
            if let Some(extra) = extra {
                parts.push(format!("undeclared: {extra}"));
            }
            return msg(format!("step {t} state keys mismatch ({})", parts.join("; ")));
        }
        let mut st: State = vec![0; spec.decls.len()];
        for (vname, val) in &step.state {
            // Every key is declared (checked just above), but a key is trace input: never index with it.
            let Some(&di) = decl_idx.get(vname.as_str()) else {
                return Err(E::Fail(format!(
                    "trace check: internal error (KeyError): {}; no verdict",
                    jrepr(vname)
                )));
            };
            let d = &spec.decls[di];
            let q = jrepr(vname);
            st[di] = match d.kind {
                DeclKind::Bool => match val {
                    PyVal::Bool(b) => u32::from(*b),
                    other => return msg(format!("step {t} variable {q}: expected bool, got {}", other.type_name())),
                },
                DeclKind::Enum => match val {
                    PyVal::Str(s) => match d.values.iter().position(|x| matches!(x, Val::Enum(e) if e == s)) {
                        Some(i) => i as u32,
                        None => return msg(format!("step {t} variable {q}: invalid enum value {}", jrepr(s))),
                    },
                    other => {
                        return msg(format!("step {t} variable {q}: expected enum string, got {}", other.type_name()))
                    }
                },
                DeclKind::Int => match val {
                    PyVal::Int(iv) => {
                        let pos = iv
                            .to_i64()
                            .and_then(|n| d.values.iter().position(|x| matches!(x, Val::Int(i) if *i == n)));
                        match pos {
                            Some(i) => i as u32,
                            None => {
                                let bound = |v: Option<&Val>| match v {
                                    Some(Val::Int(n)) => n.to_string(),
                                    _ => String::new(),
                                };
                                return msg(format!(
                                    "step {t} variable {q}: int {} outside {}..{}",
                                    int_str(iv),
                                    bound(d.values.first()),
                                    bound(d.values.last())
                                ));
                            }
                        }
                    }
                    other => return msg(format!("step {t} variable {q}: expected int, got {}", other.type_name())),
                },
            };
        }
        states.push(st);
        if let Some(a) = &step.action {
            if spec.actions.is_empty() {
                return msg(format!("step {t}: trace specifies `action` {}, but spec has no actions", jrepr(a)));
            }
            if !action_names.contains(a.as_str()) {
                return msg(format!("step {t}: undeclared action {}", jrepr(a)));
            }
        }
        actions.push(step.action.clone());
    }
    Ok(Validated { states, actions, loop_start })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cex_regexes() {
        assert_eq!(match_cex_step("  [LOOP START] Step 3: a, b"), Some((true, "3".into(), "a, b")));
        assert_eq!(match_cex_step("Step 0: (none)"), Some((false, "0".into(), "(none)")));
        assert_eq!(match_cex_step("Step 05: x"), None);
        assert_eq!(match_cex_step("[LOOP START]Step 1: x"), None);
        assert_eq!(
            match_cex_lasso("  ---> Step 3 equals Step 1: Steps 1..1 repeat forever (Liveness violated)  "),
            Some(["3".to_owned(), "1".to_owned(), "1".to_owned(), "1".to_owned()])
        );
        assert_eq!(int_literal("-0"), None);
        assert_eq!(int_literal("1\u{0662}").map(|v| v.digits), Some("12".into()));
    }

    #[test]
    fn jsonl_records() {
        let p = parse_jsonl_trace("{\"meta\": {\"loop_start\": 1}}\n\n{\"state\": {}}\r\n{\"state\": {}, \"action\": \"a\"}\n").unwrap();
        assert_eq!(p.steps.len(), 2);
        assert_eq!(p.loop_start.map(|v| v.digits), Some("1".to_owned()));
        assert_eq!(p.steps[1].action.as_deref(), Some("a"));
        let e = parse_jsonl_trace("{\"state\": {}, \"loop_start\": true}\n{\"meta\": {}}\n").err();
        assert_eq!(e, Some(E::Msg("trace JSONL line 2: `meta` is only allowed as the sole key on the first record".into())));
        let e = parse_json_trace("{\"steps\": [{\"state\": {}, \"action\": 1}]}").err();
        assert_eq!(e, Some(E::Msg("trace JSON: step 0 `action` must be a string or null".into())));
    }

    /// A state value as deep as the JSON accepts is moved, not cloned, and dropped without recursion: the
    /// trace is read in a constant stack (here a 256 KiB thread; the product runs on an 8 MiB one).
    #[test]
    fn deep_values_take_a_constant_stack() {
        let run = || {
            let arr = |n: usize| format!("{}{}", "[".repeat(n), "]".repeat(n));
            let p = parse_json_trace(&format!("{{\"steps\": [{{\"state\": {{\"x\": {}}}}}]}}", arr(9994))).unwrap();
            assert_eq!(p.steps[0].state.len(), 1);
            drop(p);
            let p = parse_jsonl_trace(&format!("{{\"state\": {{\"x\": {}}}}}\n", arr(9996))).unwrap();
            assert_eq!(p.steps[0].state.len(), 1);
        };
        std::thread::Builder::new().stack_size(256 * 1024).spawn(run).unwrap().join().unwrap();
    }

    /// Codex review of #148: an empty key is a key (emptiness is decided on the collection).
    #[test]
    fn empty_keys_are_reported() {
        let m = |r: R<ParsedTrace>| match r.err() {
            Some(E::Msg(m)) => m,
            other => panic!("{other:?}"),
        };
        assert_eq!(m(parse_json_trace("{\"\": 0, \"steps\": []}")), "trace JSON: unknown top-level key(s) ");
        assert_eq!(m(parse_json_trace("{\"steps\": [{\"state\": {}, \"\": 1}]}")), "trace JSON: step 0 unknown key(s) ");
        assert_eq!(m(parse_jsonl_trace("{\"state\": {}, \"\": 1}\n")), "trace JSONL line 1: unknown key(s) ");
        assert_eq!(m(parse_jsonl_trace("{\"meta\": {\"\": 1}}\n")), "trace JSONL line 1: unknown `meta` key(s) ");
        assert_eq!(sorted_names(std::iter::once("")), Some(String::new()));
        assert_eq!(sorted_names(std::iter::empty()), None);
    }

    /// Codex review of #148: `int()` of a `--from-cex` value or step number keeps Python's 4300-digit limit.
    #[test]
    fn cex_digit_limit() {
        let vals = [Val::Int(0)];
        let decls = [ViewDecl { name: "x".into(), kind: DeclKind::Int, values: &vals }];
        let limit = |n: usize| {
            format!(
                "trace check: internal error (ValueError): Exceeds the limit (4300 digits) for integer string conversion: \
                 value has {n} digits; use sys.set_int_max_str_digits() to increase the limit; no verdict"
            )
        };
        let run = |t: String| parse_cex_trace(&t, &decls).err();
        let nines = |n: usize| "9".repeat(n);
        assert_eq!(run(format!("Counterexample Trace:\nStep 0: x=={}\n", nines(4301))), Some(E::Fail(limit(4301))));
        assert_eq!(run(format!("Counterexample Trace:\nStep 0: x==-{}\n", nines(4301))), Some(E::Fail(limit(4301))));
        assert_eq!(run(format!("Counterexample Trace:\nStep {}: x==0\n", nines(4301))), Some(E::Fail(limit(4301))));
        assert!(matches!(run(format!("Counterexample Trace:\nStep 0: x=={}\n", nines(4300))), Some(E::Msg(_))));
        assert!(matches!(run(format!("Counterexample Trace:\nStep {}: x==0\n", nines(4300))), Some(E::Msg(_))));
    }
}
