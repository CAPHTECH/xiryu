//! JSON as `xiryu trace check` reads and writes it (Issue #137 P4b): a port of what
//! `trace_check._parse_strict_json` gets from CPython 3.13's `json.loads` (C scanner) with a
//! duplicate-key `object_pairs_hook` and a `parse_constant` that rejects `NaN` / `Infinity`, and of
//! `json.dumps(..., ensure_ascii=False)` (indented and compact) for the report.
//!
//! Error texts, positions (`line L column C (char P)`, in code points) and the order in which errors
//! are found are CPython's. The nesting limit is the one measured through `xiryu.py trace check` on
//! CPython 3.13.5: a container opened at depth 9999 (1-based), or an object closed at depth 9997 (its
//! `object_pairs_hook` call adds 2), is a `RecursionError` there.
//!
//! A lone surrogate written as a `\uXXXX` escape is held as U+F0000 + (cp - 0xD800), a private-use
//! character (Rust strings
//! cannot hold surrogates); [`restore_surrogates`] turns its escapes in a message back into Python's.

use std::fmt::Write as _;

use crate::json::write_json_str;
use crate::py_text::{py_repr, PyInt};

/// Deepest container nesting `json.loads` reached in `xiryu.py trace check` (CPython 3.13.5).
const MAX_DEPTH: usize = 9998;
/// Extra C recursion of the `object_pairs_hook` call made when an object closes.
const HOOK_DEPTH: usize = 2;
/// `sys.get_int_max_str_digits()` default.
const INT_MAX_STR_DIGITS: usize = 4300;
const SURROGATE_BASE: u32 = 0xF_0000;

/// A decoded JSON value, as the Python types `trace check` tells apart.
#[derive(Debug, Clone, PartialEq)]
pub enum PyVal {
    Null,
    Bool(bool),
    Int(PyInt),
    Float,
    Str(String),
    List(Vec<PyVal>),
    /// Keys in document order (duplicates are rejected).
    Dict(Vec<(String, PyVal)>),
}

impl PyVal {
    /// `type(v).__name__`.
    pub fn type_name(&self) -> &'static str {
        match self {
            PyVal::Null => "NoneType",
            PyVal::Bool(_) => "bool",
            PyVal::Int(_) => "int",
            PyVal::Float => "float",
            PyVal::Str(_) => "str",
            PyVal::List(_) => "list",
            PyVal::Dict(_) => "dict",
        }
    }

    pub fn get(&self, key: &str) -> Option<&PyVal> {
        match self {
            PyVal::Dict(items) => items.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }
}

/// `str(int)`.
pub fn int_str(v: &PyInt) -> String {
    if v.digits.is_empty() {
        "0".to_owned()
    } else if v.neg {
        format!("-{}", v.digits)
    } else {
        v.digits.clone()
    }
}

/// Why a document did not decode, before the caller's context is added.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum JsonError {
    /// `ValueError` text (`JSONDecodeError` with its position, or a hook's message).
    Invalid(String),
    /// `RecursionError`.
    Depth,
}

impl JsonError {
    /// The `XiryuError` text of `_parse_strict_json` for `ctx`.
    pub fn message(&self, ctx: &str) -> String {
        match self {
            JsonError::Invalid(m) => format!("{ctx}: invalid JSON ({m})"),
            JsonError::Depth => format!("{ctx}: JSON nesting depth exceeded"),
        }
    }
}

struct Doc {
    chars: Vec<char>,
}

enum Frame {
    List(Vec<PyVal>),
    Dict(Vec<(String, PyVal)>, String),
}

/// Not a value at this position (`StopIteration(idx)` of the scanner).
enum Scan {
    Stop(usize),
    Err(JsonError),
}

impl From<JsonError> for Scan {
    fn from(e: JsonError) -> Self {
        Scan::Err(e)
    }
}

impl Doc {
    fn at(&self, i: usize) -> Option<char> {
        self.chars.get(i).copied()
    }

    /// `JSONDecodeError(msg, doc, pos)` as text.
    fn err(&self, msg: &str, pos: usize) -> JsonError {
        let before = &self.chars[..pos.min(self.chars.len())];
        let lineno = before.iter().filter(|&&c| c == '\n').count() + 1;
        let colno = match before.iter().rposition(|&c| c == '\n') {
            Some(nl) => pos - nl,
            None => pos + 1,
        };
        JsonError::Invalid(format!("{msg}: line {lineno} column {colno} (char {pos})"))
    }

    fn skip_ws(&self, mut i: usize) -> usize {
        while matches!(self.at(i), Some(' ' | '\t' | '\n' | '\r')) {
            i += 1;
        }
        i
    }

    fn is_digit(&self, i: usize) -> bool {
        self.at(i).is_some_and(|c| c.is_ascii_digit())
    }

    fn matches(&self, i: usize, word: &str) -> bool {
        let n = word.chars().count();
        // `idx + n - 1 < length` and the characters equal.
        i + n <= self.chars.len() && word.chars().enumerate().all(|(k, c)| self.chars[i + k] == c)
    }

    /// `scanstring_unicode(pystr, end, strict=True)`: `end` is just after the opening quote.
    fn scan_string(&self, mut end: usize) -> Result<(String, usize), JsonError> {
        let len = self.chars.len();
        let begin = end - 1;
        let mut out = String::new();
        loop {
            let mut next = end;
            let mut c = '\0';
            while next < len {
                c = self.chars[next];
                if c == '"' || c == '\\' {
                    break;
                }
                if (c as u32) <= 0x1f {
                    return Err(self.err("Invalid control character at", next));
                }
                next += 1;
            }
            if next == len {
                return Err(self.err("Unterminated string starting at", begin));
            }
            out.extend(&self.chars[end..next]);
            next += 1;
            if c == '"' {
                end = next;
                break;
            }
            if next == len {
                return Err(self.err("Unterminated string starting at", begin));
            }
            let esc = self.chars[next];
            if esc != 'u' {
                end = next + 1;
                out.push(match esc {
                    '"' | '\\' | '/' => esc,
                    'b' => '\u{8}',
                    'f' => '\u{c}',
                    'n' => '\n',
                    'r' => '\r',
                    't' => '\t',
                    _ => return Err(self.err("Invalid \\escape", end - 2)),
                });
                continue;
            }
            next += 1;
            end = next + 4;
            if end >= len {
                return Err(self.err("Invalid \\uXXXX escape", next - 1));
            }
            let mut cp = self.hex4(next).ok_or_else(|| self.err("Invalid \\uXXXX escape", end - 5))?;
            if (0xD800..0xDC00).contains(&cp)
                && end + 6 < len
                && self.chars[end] == '\\'
                && self.chars[end + 1] == 'u'
            {
                let c2 = self.hex4(end + 2).ok_or_else(|| self.err("Invalid \\uXXXX escape", end + 1))?;
                if (0xDC00..0xE000).contains(&c2) {
                    cp = 0x10000 + ((cp - 0xD800) << 10) + (c2 - 0xDC00);
                    end += 6;
                }
            }
            out.push(match cp {
                0xD800..=0xDFFF => char::from_u32(SURROGATE_BASE + (cp - 0xD800)),
                _ => char::from_u32(cp),
            }
            .unwrap_or('\u{fffd}'));
        }
        Ok((out, end))
    }

    fn hex4(&self, at: usize) -> Option<u32> {
        let mut v = 0u32;
        for k in 0..4 {
            v = (v << 4) | self.at(at + k)?.to_digit(16)?;
        }
        Some(v)
    }

    /// `_match_number_unicode`.
    fn scan_number(&self, start: usize) -> Result<(PyVal, usize), Scan> {
        let len = self.chars.len();
        let end_idx = len.wrapping_sub(1);
        let mut idx = start;
        if self.at(idx) == Some('-') {
            idx += 1;
            if idx >= len {
                return Err(Scan::Stop(start));
            }
        }
        match self.at(idx) {
            Some('1'..='9') => {
                idx += 1;
                while self.is_digit(idx) {
                    idx += 1;
                }
            }
            Some('0') => idx += 1,
            _ => return Err(Scan::Stop(start)),
        }
        let mut is_float = false;
        if idx < end_idx && self.at(idx) == Some('.') && self.is_digit(idx + 1) {
            is_float = true;
            idx += 2;
            while self.is_digit(idx) {
                idx += 1;
            }
        }
        if idx < end_idx && matches!(self.at(idx), Some('e' | 'E')) {
            let e_start = idx;
            idx += 1;
            if idx < end_idx && matches!(self.at(idx), Some('-' | '+')) {
                idx += 1;
            }
            while self.is_digit(idx) {
                idx += 1;
            }
            if self.is_digit(idx - 1) {
                is_float = true;
            } else {
                idx = e_start;
            }
        }
        if is_float {
            return Ok((PyVal::Float, idx));
        }
        let text: String = self.chars[start..idx].iter().collect();
        let (neg, digits) = match text.strip_prefix('-') {
            Some(d) => (true, d),
            None => (false, text.as_str()),
        };
        if digits.len() > INT_MAX_STR_DIGITS {
            return Err(Scan::Err(JsonError::Invalid(format!(
                "Exceeds the limit ({INT_MAX_STR_DIGITS} digits) for integer string conversion: value has {} digits; \
                 use sys.set_int_max_str_digits() to increase the limit",
                digits.len()
            ))));
        }
        let digits = digits.trim_start_matches('0').to_owned();
        Ok((PyVal::Int(PyInt { neg: neg && !digits.is_empty(), digits }), idx))
    }

    fn constant(name: &str) -> Scan {
        Scan::Err(JsonError::Invalid(format!("non-standard JSON constant {} is not allowed", py_repr(name))))
    }

    /// `scan_once` at `idx`, iteratively (no native recursion, whatever the nesting).
    fn scan_value(&self, mut idx: usize) -> Result<(PyVal, usize), Scan> {
        let mut stack: Vec<Frame> = Vec::new();
        'value: loop {
            let len = self.chars.len();
            let (mut v, next) = match self.at(idx) {
                None => return Err(Scan::Stop(idx)),
                Some('"') => {
                    let (s, next) = self.scan_string(idx + 1)?;
                    (PyVal::Str(s), next)
                }
                Some('{') => {
                    if stack.len() + 1 > MAX_DEPTH {
                        return Err(Scan::Err(JsonError::Depth));
                    }
                    let i = self.skip_ws(idx + 1);
                    if self.at(i) == Some('}') {
                        if stack.len() + 1 + HOOK_DEPTH > MAX_DEPTH {
                            return Err(Scan::Err(JsonError::Depth));
                        }
                        (PyVal::Dict(Vec::new()), i + 1)
                    } else {
                        let (key, i) = self.object_key(i)?;
                        stack.push(Frame::Dict(Vec::new(), key));
                        idx = i;
                        continue 'value;
                    }
                }
                Some('[') => {
                    if stack.len() + 1 > MAX_DEPTH {
                        return Err(Scan::Err(JsonError::Depth));
                    }
                    let i = self.skip_ws(idx + 1);
                    if self.at(i) == Some(']') {
                        (PyVal::List(Vec::new()), i + 1)
                    } else {
                        stack.push(Frame::List(Vec::new()));
                        idx = i;
                        continue 'value;
                    }
                }
                Some('n') if idx + 3 < len && self.matches(idx, "null") => (PyVal::Null, idx + 4),
                Some('t') if idx + 3 < len && self.matches(idx, "true") => (PyVal::Bool(true), idx + 4),
                Some('f') if idx + 4 < len && self.matches(idx, "false") => (PyVal::Bool(false), idx + 5),
                Some('N') if idx + 2 < len && self.matches(idx, "NaN") => return Err(Self::constant("NaN")),
                Some('I') if idx + 7 < len && self.matches(idx, "Infinity") => {
                    return Err(Self::constant("Infinity"))
                }
                Some('-') if idx + 8 < len && self.matches(idx, "-Infinity") => {
                    return Err(Self::constant("-Infinity"))
                }
                Some(_) => self.scan_number(idx)?,
            };
            idx = next;
            // Attach `v` to the open containers, closing those that end here.
            loop {
                let depth = stack.len();
                match stack.last_mut() {
                    None => return Ok((v, idx)),
                    Some(Frame::List(items)) => {
                        items.push(v);
                        idx = self.skip_ws(idx);
                        if self.at(idx) == Some(']') {
                            let Some(Frame::List(items)) = stack.pop() else { unreachable!() };
                            v = PyVal::List(items);
                            idx += 1;
                            continue;
                        }
                        if self.at(idx) != Some(',') {
                            return Err(Scan::Err(self.err("Expecting ',' delimiter", idx)));
                        }
                        let comma = idx;
                        idx = self.skip_ws(idx + 1);
                        if self.at(idx) == Some(']') {
                            return Err(Scan::Err(self.err("Illegal trailing comma before end of array", comma)));
                        }
                        continue 'value;
                    }
                    Some(Frame::Dict(pairs, key)) => {
                        pairs.push((std::mem::take(key), v));
                        idx = self.skip_ws(idx);
                        if self.at(idx) == Some('}') {
                            if depth + HOOK_DEPTH > MAX_DEPTH {
                                return Err(Scan::Err(JsonError::Depth));
                            }
                            let Some(Frame::Dict(pairs, _)) = stack.pop() else { unreachable!() };
                            for (i, (k, _)) in pairs.iter().enumerate() {
                                if pairs[..i].iter().any(|(k0, _)| k0 == k) {
                                    return Err(Scan::Err(JsonError::Invalid(format!(
                                        "duplicate JSON key {}",
                                        py_repr(k)
                                    ))));
                                }
                            }
                            v = PyVal::Dict(pairs);
                            idx += 1;
                            continue;
                        }
                        if self.at(idx) != Some(',') {
                            return Err(Scan::Err(self.err("Expecting ',' delimiter", idx)));
                        }
                        let comma = idx;
                        idx = self.skip_ws(idx + 1);
                        if self.at(idx) == Some('}') {
                            return Err(Scan::Err(self.err("Illegal trailing comma before end of object", comma)));
                        }
                        let (k, i) = self.object_key(idx)?;
                        *key = k;
                        idx = i;
                        continue 'value;
                    }
                }
            }
        }
    }

    /// A key, its `:` and the whitespace after it, at `idx`: (key, index of the value).
    fn object_key(&self, idx: usize) -> Result<(String, usize), Scan> {
        if self.at(idx) != Some('"') {
            return Err(Scan::Err(self.err("Expecting property name enclosed in double quotes", idx)));
        }
        let (key, next) = self.scan_string(idx + 1)?;
        let i = self.skip_ws(next);
        if self.at(i) != Some(':') {
            return Err(Scan::Err(self.err("Expecting ':' delimiter", i)));
        }
        Ok((key, self.skip_ws(i + 1)))
    }
}

/// `json.loads(text, object_pairs_hook=<reject duplicates>, parse_constant=<reject>)`.
pub fn loads(text: &str) -> Result<PyVal, JsonError> {
    let doc = Doc { chars: text.chars().collect() };
    if doc.at(0) == Some('\u{feff}') {
        return Err(doc.err("Unexpected UTF-8 BOM (decode using utf-8-sig)", 0));
    }
    let start = doc.skip_ws(0);
    let (v, end) = match doc.scan_value(start) {
        Ok(x) => x,
        Err(Scan::Stop(pos)) => return Err(doc.err("Expecting value", pos)),
        Err(Scan::Err(e)) => return Err(e),
    };
    let end = doc.skip_ws(end);
    if end != doc.chars.len() {
        return Err(doc.err("Extra data", end));
    }
    Ok(v)
}

/// Turn the escapes Python gives a lone surrogate back on: `\U000f0xxx` (`repr`) and `\u{f0xxx}`
/// (`printable`) of the held character become `\ud8xx` / `\u{d8xx}`.
pub fn restore_surrogates(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    loop {
        let Some(i) = rest.find('\\') else {
            out.push_str(rest);
            return out;
        };
        out.push_str(&rest[..i]);
        rest = &rest[i..];
        let conv = |hex: &str| u32::from_str_radix(hex, 16).ok().filter(|&c| (SURROGATE_BASE..SURROGATE_BASE + 0x800).contains(&c));
        if let Some(cp) = rest.get(2..10).filter(|_| rest.starts_with("\\U")).and_then(conv) {
            let _ = write!(out, "\\u{:04x}", cp - SURROGATE_BASE + 0xD800);
            rest = &rest[10..];
        } else if let Some(cp) = rest
            .strip_prefix("\\u{")
            .and_then(|r| r.find('}').map(|e| &r[..e]))
            .filter(|h| h.len() == 5)
            .and_then(conv)
        {
            let _ = write!(out, "\\u{{{:x}}}", cp - SURROGATE_BASE + 0xD800);
            rest = &rest[9..];
        } else {
            out.push('\\');
            rest = &rest[1..];
        }
    }
}

/// A report value, in the key order it is built in.
#[derive(Debug, Clone, PartialEq)]
pub enum Out {
    Null,
    Bool(bool),
    Int(i64),
    Str(String),
    List(Vec<Out>),
    Obj(Vec<(&'static str, Out)>),
}

impl Out {
    pub fn opt_str(v: Option<&str>) -> Out {
        v.map_or(Out::Null, |s| Out::Str(s.to_owned()))
    }
    pub fn opt_int(v: Option<usize>) -> Out {
        v.map_or(Out::Null, |n| Out::Int(n as i64))
    }
    pub fn opt_bool(v: Option<bool>) -> Out {
        v.map_or(Out::Null, Out::Bool)
    }
    pub fn get(&self, key: &str) -> Option<&Out> {
        match self {
            Out::Obj(items) => items.iter().find(|(k, _)| *k == key).map(|(_, v)| v),
            _ => None,
        }
    }
    pub fn as_str(&self) -> Option<&str> {
        match self {
            Out::Str(s) => Some(s),
            _ => None,
        }
    }

    /// `json.dumps(v, indent=2, ensure_ascii=False)`.
    pub fn dumps_indented(&self) -> String {
        let mut out = String::new();
        self.write(&mut out, Some(0));
        out
    }

    /// `json.dumps(v, ensure_ascii=False, separators=(",", ":"))`.
    pub fn dumps_compact(&self) -> String {
        let mut out = String::new();
        self.write(&mut out, None);
        out
    }

    fn write(&self, out: &mut String, indent: Option<usize>) {
        let newline = |out: &mut String, level: usize| {
            out.push('\n');
            out.push_str(&" ".repeat(2 * level));
        };
        match self {
            Out::Null => out.push_str("null"),
            Out::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Out::Int(n) => {
                let _ = write!(out, "{n}");
            }
            Out::Str(s) => write_json_str(s, out),
            Out::List(items) if items.is_empty() => out.push_str("[]"),
            Out::Obj(items) if items.is_empty() => out.push_str("{}"),
            Out::List(items) => {
                out.push('[');
                for (i, v) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    if let Some(l) = indent {
                        newline(out, l + 1);
                    }
                    v.write(out, indent.map(|l| l + 1));
                }
                if let Some(l) = indent {
                    newline(out, l);
                }
                out.push(']');
            }
            Out::Obj(items) => {
                out.push('{');
                for (i, (k, v)) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    if let Some(l) = indent {
                        newline(out, l + 1);
                    }
                    write_json_str(k, out);
                    out.push_str(if indent.is_some() { ": " } else { ":" });
                    v.write(out, indent.map(|l| l + 1));
                }
                if let Some(l) = indent {
                    newline(out, l);
                }
                out.push('}');
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn err(text: &str) -> String {
        match loads(text) {
            Err(e) => e.message("ctx"),
            Ok(v) => format!("OK {v:?}"),
        }
    }

    /// Texts and messages taken from CPython 3.13.5 (`trace_check._parse_strict_json(text, "ctx")`).
    #[test]
    fn messages_match_cpython() {
        let cases: &[(&str, &str)] = &[
            ("{\"a\":1,\"a\":2}", "ctx: invalid JSON (duplicate JSON key 'a')"),
            ("\u{feff}{}", "ctx: invalid JSON (Unexpected UTF-8 BOM (decode using utf-8-sig): line 1 column 1 (char 0))"),
            ("[1,]", "ctx: invalid JSON (Illegal trailing comma before end of array: line 1 column 3 (char 2))"),
            ("{\"a\":1,}", "ctx: invalid JSON (Illegal trailing comma before end of object: line 1 column 7 (char 6))"),
            ("NaN", "ctx: invalid JSON (non-standard JSON constant 'NaN' is not allowed)"),
            ("-Infinity", "ctx: invalid JSON (non-standard JSON constant '-Infinity' is not allowed)"),
            ("-Inf", "ctx: invalid JSON (Expecting value: line 1 column 1 (char 0))"),
            ("[\"\\u12\"]", "ctx: invalid JSON (Invalid \\uXXXX escape: line 1 column 4 (char 3))"),
            ("\"\\u004", "ctx: invalid JSON (Invalid \\uXXXX escape: line 1 column 3 (char 2))"),
            ("\"abc", "ctx: invalid JSON (Unterminated string starting at: line 1 column 1 (char 0))"),
            ("{\"a\" 1}", "ctx: invalid JSON (Expecting ':' delimiter: line 1 column 6 (char 5))"),
            ("[1 2]", "ctx: invalid JSON (Expecting ',' delimiter: line 1 column 4 (char 3))"),
            ("1 2", "ctx: invalid JSON (Extra data: line 1 column 3 (char 2))"),
            ("", "ctx: invalid JSON (Expecting value: line 1 column 1 (char 0))"),
            ("  ", "ctx: invalid JSON (Expecting value: line 1 column 3 (char 2))"),
            ("-", "ctx: invalid JSON (Expecting value: line 1 column 1 (char 0))"),
            ("01", "ctx: invalid JSON (Extra data: line 1 column 2 (char 1))"),
            ("1.", "ctx: invalid JSON (Extra data: line 1 column 2 (char 1))"),
            ("1e+", "ctx: invalid JSON (Extra data: line 1 column 2 (char 1))"),
            ("{\"a\":NaN,\"a\":1}", "ctx: invalid JSON (non-standard JSON constant 'NaN' is not allowed)"),
            ("\"\\x\"", "ctx: invalid JSON (Invalid \\escape: line 1 column 2 (char 1))"),
            ("\"a\nb\"", "ctx: invalid JSON (Invalid control character at: line 1 column 3 (char 2))"),
        ];
        for (text, want) in cases {
            assert_eq!(&err(text), want, "{text:?}");
        }
        let big = "1".repeat(4301);
        assert!(err(&big).contains("value has 4301 digits"));
        assert!(err(&format!("-{}", "1".repeat(4300))).starts_with("OK"));
    }

    #[test]
    fn nesting_limit_is_the_measured_one() {
        let arr = |n: usize| format!("{}{}", "[".repeat(n), "]".repeat(n));
        let obj = |n: usize| format!("{}1{}", "{\"a\":".repeat(n), "}".repeat(n));
        assert!(loads(&arr(9998)).is_ok());
        assert_eq!(loads(&arr(9999)), Err(JsonError::Depth));
        assert!(loads(&obj(9996)).is_ok());
        assert_eq!(loads(&obj(9997)), Err(JsonError::Depth));
        assert_eq!(loads(&arr(200_000)), Err(JsonError::Depth));
    }

    #[test]
    fn surrogates_round_trip_in_messages() {
        let PyVal::Str(s) = loads("\"\\ud800x\\udfff\"").unwrap() else { panic!() };
        assert_eq!(restore_surrogates(&py_repr(&s)), "'\\ud800x\\udfff'");
        assert_eq!(restore_surrogates(&crate::meta_common::printable(&s)), "\\u{d800}x\\u{dfff}");
        let PyVal::Str(pair) = loads("\"\\ud83d\\ude00\"").unwrap() else { panic!() };
        assert_eq!(pair, "\u{1f600}");
    }

    #[test]
    fn dumps_match_python() {
        let v = Out::Obj(vec![
            ("a", Out::List(vec![])),
            ("b", Out::List(vec![Out::Int(1), Out::Obj(vec![("c", Out::Null)])])),
            ("d", Out::Obj(vec![])),
            ("e", Out::Str("\u{e9}\n\"".into())),
        ]);
        assert_eq!(
            v.dumps_indented(),
            "{\n  \"a\": [],\n  \"b\": [\n    1,\n    {\n      \"c\": null\n    }\n  ],\n  \"d\": {},\n  \"e\": \"\u{e9}\\n\\\"\"\n}"
        );
        assert_eq!(v.dumps_compact(), "{\"a\":[],\"b\":[1,{\"c\":null}],\"d\":{},\"e\":\"\u{e9}\\n\\\"\"}");
    }
}
