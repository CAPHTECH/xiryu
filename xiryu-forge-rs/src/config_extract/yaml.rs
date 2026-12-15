//! Strict YAML-subset and duplicate-rejecting JSON parser (`Val`).

use std::collections::HashSet;

use super::{py_repr, ConfigExtractError};

#[derive(Debug, Clone, PartialEq)]
pub enum Val {
    Null,
    Bool(bool),
    Int(i128),
    Float(f64),
    Str(String),
    List(Vec<Val>),
    Map(Vec<(String, Val)>),
}

impl Val {
    pub fn py_type_name(&self) -> &'static str {
        match self {
            Val::Null => "NoneType",
            Val::Bool(_) => "bool",
            Val::Int(_) => "int",
            Val::Float(_) => "float",
            Val::Str(_) => "str",
            Val::List(_) => "list",
            Val::Map(_) => "dict",
        }
    }

    pub fn py_repr(&self) -> String {
        match self {
            Val::Null => "None".to_string(),
            Val::Bool(true) => "True".to_string(),
            Val::Bool(false) => "False".to_string(),
            Val::Int(n) => n.to_string(),
            Val::Float(f) => {
                if f.is_nan() {
                    "nan".to_string()
                } else if f.is_infinite() {
                    if f.is_sign_positive() {
                        "inf".to_string()
                    } else {
                        "-inf".to_string()
                    }
                } else {
                    let s = format!("{f}");
                    if s.contains('.') || s.contains('e') || s.contains('E') {
                        s
                    } else {
                        format!("{s}.0")
                    }
                }
            }
            Val::Str(s) => py_repr(s),
            Val::List(items) => {
                let parts: Vec<String> = items.iter().map(Val::py_repr).collect();
                format!("[{}]", parts.join(", "))
            }
            Val::Map(entries) => {
                let parts: Vec<String> = entries
                    .iter()
                    .map(|(k, v)| format!("{}: {}", py_repr(k), v.py_repr()))
                    .collect();
                format!("{{{}}}", parts.join(", "))
            }
        }
    }

    pub fn is_truthy(&self) -> bool {
        match self {
            Val::Null => false,
            Val::Bool(b) => *b,
            Val::Int(n) => *n != 0,
            Val::Float(f) => *f != 0.0,
            Val::Str(s) => !s.is_empty(),
            Val::List(l) => !l.is_empty(),
            Val::Map(m) => !m.is_empty(),
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            Val::Str(s) => Some(s.as_str()),
            _ => None,
        }
    }

    pub fn as_int_strict(&self) -> Option<i128> {
        match self {
            Val::Int(n) => Some(*n),
            _ => None,
        }
    }

    pub fn as_list(&self) -> Option<&[Val]> {
        match self {
            Val::List(l) => Some(l.as_slice()),
            _ => None,
        }
    }

    pub fn as_map(&self) -> Option<&[(String, Val)]> {
        match self {
            Val::Map(m) => Some(m.as_slice()),
            _ => None,
        }
    }

    pub fn str_or_empty(&self) -> String {
        match self {
            Val::Null => String::new(),
            Val::Bool(true) => "True".to_string(),
            Val::Bool(false) => "False".to_string(),
            Val::Int(n) => n.to_string(),
            Val::Float(f) => f.to_string(),
            Val::Str(s) => s.clone(),
            Val::List(_) | Val::Map(_) => self.py_repr(),
        }
    }
}

pub fn map_get<'a>(entries: &'a [(String, Val)], key: &str) -> Option<&'a Val> {
    entries.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

pub fn is_valid_int_str(s: &str) -> bool {
    let b = s.as_bytes();
    if b.is_empty() {
        return false;
    }
    let rest = if b[0] == b'-' { &b[1..] } else { b };
    if rest.is_empty() {
        return false;
    }
    if rest == b"0" {
        return true;
    }
    rest[0] >= b'1' && rest[0] <= b'9' && rest[1..].iter().all(|c| c.is_ascii_digit())
}

fn is_valid_float_str(s: &str) -> bool {
    let b = s.as_bytes();
    let mut i = 0usize;
    if i < b.len() && b[i] == b'-' {
        i += 1;
    }
    if i >= b.len() {
        return false;
    }
    if b[i] == b'0' {
        i += 1;
    } else if b[i] >= b'1' && b[i] <= b'9' {
        i += 1;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
        }
    } else {
        return false;
    }
    let mut saw_frac_or_exp = false;
    if i < b.len() && b[i] == b'.' {
        i += 1;
        let frac_start = i;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
        }
        if i == frac_start {
            return false;
        }
        saw_frac_or_exp = true;
    }
    if i < b.len() && (b[i] == b'e' || b[i] == b'E') {
        i += 1;
        if i < b.len() && (b[i] == b'+' || b[i] == b'-') {
            i += 1;
        }
        let exp_start = i;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
        }
        if i == exp_start {
            return false;
        }
        saw_frac_or_exp = true;
    }
    saw_frac_or_exp && i == b.len()
}

fn is_block_scalar_header(s: &str) -> bool {
    let b = s.as_bytes();
    if b.is_empty() || (b[0] != b'|' && b[0] != b'>') {
        return false;
    }
    let rest = &b[1..];
    if rest.is_empty() {
        return true;
    }
    let (digits, chomp_ok) = if rest[0] == b'+' || rest[0] == b'-' {
        (&rest[1..], true)
    } else if rest.last().is_some_and(|&c| c == b'+' || c == b'-') {
        (&rest[..rest.len() - 1], true)
    } else {
        (rest, false)
    };
    let _ = chomp_ok;
    digits.iter().all(|c| c.is_ascii_digit())
}

// =========================================================================
// Duplicate-rejecting JSON parser with line numbers
// =========================================================================

#[derive(Debug)]
pub enum JsonErr {
    DuplicateKey(String),
    Syntax { line: usize, msg: String },
}

struct JsonScanner<'a> {
    chars: Vec<char>,
    pos: usize,
    line: usize,
    _marker: std::marker::PhantomData<&'a str>,
}

impl<'a> JsonScanner<'a> {
    fn new(s: &'a str) -> Self {
        Self {
            chars: s.chars().collect(),
            pos: 0,
            line: 1,
            _marker: std::marker::PhantomData,
        }
    }

    fn peek(&self) -> Option<char> {
        self.chars.get(self.pos).copied()
    }

    fn advance(&mut self) -> Option<char> {
        let ch = self.chars.get(self.pos).copied()?;
        self.pos += 1;
        if ch == '\n' {
            self.line += 1;
        }
        Some(ch)
    }

    fn skip_ws(&mut self) {
        while let Some(c) = self.peek() {
            if matches!(c, ' ' | '\t' | '\n' | '\r') {
                self.advance();
            } else {
                break;
            }
        }
    }

    fn err_syn(&self, msg: impl Into<String>) -> JsonErr {
        JsonErr::Syntax {
            line: self.line,
            msg: msg.into(),
        }
    }

    fn starts_with_str(&self, kw: &str) -> bool {
        let kchars: Vec<char> = kw.chars().collect();
        if self.pos + kchars.len() > self.chars.len() {
            return false;
        }
        self.chars[self.pos..self.pos + kchars.len()] == kchars[..]
    }

    fn consume_chars(&mut self, n: usize) {
        for _ in 0..n {
            self.advance();
        }
    }

    fn parse_string(&mut self) -> Result<String, JsonErr> {
        let start_line = self.line;
        if self.advance() != Some('"') {
            return Err(self.err_syn("expected '\"'"));
        }
        let mut out = String::new();
        while let Some(c) = self.peek() {
            if c == '"' {
                self.advance();
                return Ok(out);
            }
            if (c as u32) < 0x20 {
                return Err(JsonErr::Syntax {
                    line: self.line,
                    msg: "Invalid control character".to_string(),
                });
            }
            self.advance();
            if c != '\\' {
                out.push(c);
                continue;
            }
            let Some(esc) = self.advance() else {
                return Err(JsonErr::Syntax {
                    line: start_line,
                    msg: "Unterminated string".to_string(),
                });
            };
            match esc {
                '"' => out.push('"'),
                '\\' => out.push('\\'),
                '/' => out.push('/'),
                'b' => out.push('\x08'),
                'f' => out.push('\x0c'),
                'n' => out.push('\n'),
                'r' => out.push('\r'),
                't' => out.push('\t'),
                'u' => {
                    let code = self.read_hex4()?;
                    if (0xD800..=0xDBFF).contains(&code) {
                        if self.pos + 2 <= self.chars.len()
                            && self.chars[self.pos] == '\\'
                            && self.chars[self.pos + 1] == 'u'
                        {
                            let saved_pos = self.pos;
                            let saved_line = self.line;
                            self.advance();
                            self.advance();
                            let low = self.read_hex4()?;
                            if (0xDC00..=0xDFFF).contains(&low) {
                                let cp = 0x10000
                                    + (((code - 0xD800) << 10) | (low - 0xDC00));
                                let ch = char::from_u32(cp)
                                    .ok_or_else(|| self.err_syn("Invalid unicode codepoint"))?;
                                out.push(ch);
                                continue;
                            }
                            self.pos = saved_pos;
                            self.line = saved_line;
                        }
                        return Err(self.err_syn("Unpaired UTF-16 surrogate in JSON"));
                    }
                    let ch = char::from_u32(code)
                        .ok_or_else(|| self.err_syn("Invalid unicode escape"))?;
                    out.push(ch);
                }
                _ => return Err(self.err_syn(format!("Invalid \\escape: {esc:?}"))),
            }
        }
        Err(JsonErr::Syntax {
            line: start_line,
            msg: "Unterminated string".to_string(),
        })
    }

    fn read_hex4(&mut self) -> Result<u32, JsonErr> {
        let mut s = String::with_capacity(4);
        for _ in 0..4 {
            let Some(c) = self.advance() else {
                return Err(self.err_syn("Invalid \\uXXXX escape"));
            };
            if !c.is_ascii_hexdigit() {
                return Err(self.err_syn("Invalid \\uXXXX escape"));
            }
            s.push(c);
        }
        u32::from_str_radix(&s, 16).map_err(|_| self.err_syn("Invalid \\uXXXX escape"))
    }

    fn parse_number(&mut self) -> Result<Val, JsonErr> {
        let start = self.pos;
        let mut is_float = false;
        if self.peek() == Some('-') {
            self.advance();
        }
        match self.peek() {
            Some('0') => {
                self.advance();
                if self.peek().is_some_and(|c| c.is_ascii_digit()) {
                    return Err(self.err_syn("Leading zero in JSON number"));
                }
            }
            Some(c) if c >= '1' && c <= '9' => {
                self.advance();
                while self.peek().is_some_and(|d| d.is_ascii_digit()) {
                    self.advance();
                }
            }
            _ => return Err(self.err_syn("Invalid JSON number")),
        }
        if self.peek() == Some('.') {
            is_float = true;
            self.advance();
            if !self.peek().is_some_and(|d| d.is_ascii_digit()) {
                return Err(self.err_syn("Expected digit after decimal point"));
            }
            while self.peek().is_some_and(|d| d.is_ascii_digit()) {
                self.advance();
            }
        }
        if matches!(self.peek(), Some('e' | 'E')) {
            is_float = true;
            self.advance();
            if matches!(self.peek(), Some('+' | '-')) {
                self.advance();
            }
            if !self.peek().is_some_and(|d| d.is_ascii_digit()) {
                return Err(self.err_syn("Expected digit in exponent"));
            }
            while self.peek().is_some_and(|d| d.is_ascii_digit()) {
                self.advance();
            }
        }
        let s: String = self.chars[start..self.pos].iter().collect();
        if is_float {
            let f = s
                .parse::<f64>()
                .map_err(|_| self.err_syn("Invalid float literal"))?;
            Ok(Val::Float(f))
        } else if let Ok(n) = s.parse::<i128>() {
            Ok(Val::Int(n))
        } else {
            let f = s
                .parse::<f64>()
                .map_err(|_| self.err_syn("Integer overflow"))?;
            Ok(Val::Float(f))
        }
    }

    fn parse_val(&mut self, depth: usize) -> Result<Val, JsonErr> {
        if depth > 256 {
            return Err(self.err_syn("Maximum JSON nesting depth exceeded"));
        }
        self.skip_ws();
        let Some(c) = self.peek() else {
            return Err(self.err_syn("Expecting value"));
        };
        match c {
            '{' => self.parse_object(depth + 1),
            '[' => self.parse_array(depth + 1),
            '"' => Ok(Val::Str(self.parse_string()?)),
            't' if self.starts_with_str("true") => {
                self.consume_chars(4);
                Ok(Val::Bool(true))
            }
            'f' if self.starts_with_str("false") => {
                self.consume_chars(5);
                Ok(Val::Bool(false))
            }
            'n' if self.starts_with_str("null") => {
                self.consume_chars(4);
                Ok(Val::Null)
            }
            'N' if self.starts_with_str("NaN") => {
                self.consume_chars(3);
                Ok(Val::Float(f64::NAN))
            }
            'I' if self.starts_with_str("Infinity") => {
                self.consume_chars(8);
                Ok(Val::Float(f64::INFINITY))
            }
            '-' if self.starts_with_str("-Infinity") => {
                self.consume_chars(9);
                Ok(Val::Float(f64::NEG_INFINITY))
            }
            '-' | '0'..='9' => self.parse_number(),
            _ => Err(self.err_syn("Expecting value")),
        }
    }

    fn parse_array(&mut self, depth: usize) -> Result<Val, JsonErr> {
        self.advance();
        self.skip_ws();
        let mut items = Vec::new();
        if self.peek() == Some(']') {
            self.advance();
            return Ok(Val::List(items));
        }
        loop {
            items.push(self.parse_val(depth)?);
            self.skip_ws();
            match self.advance() {
                Some(',') => {}
                Some(']') => return Ok(Val::List(items)),
                _ => return Err(self.err_syn("Expecting ',' or ']' delimiter")),
            }
        }
    }

    fn parse_object(&mut self, depth: usize) -> Result<Val, JsonErr> {
        self.advance();
        self.skip_ws();
        let mut entries = Vec::new();
        let mut seen = HashSet::new();
        if self.peek() == Some('}') {
            self.advance();
            return Ok(Val::Map(entries));
        }
        loop {
            self.skip_ws();
            if self.peek() != Some('"') {
                return Err(self.err_syn("Expecting property name enclosed in double quotes"));
            }
            let key = self.parse_string()?;
            self.skip_ws();
            if self.advance() != Some(':') {
                return Err(self.err_syn("Expecting ':' delimiter"));
            }
            let val = self.parse_val(depth)?;
            if !seen.insert(key.clone()) {
                return Err(JsonErr::DuplicateKey(key));
            }
            entries.push((key, val));
            self.skip_ws();
            match self.advance() {
                Some(',') => {}
                Some('}') => return Ok(Val::Map(entries)),
                _ => return Err(self.err_syn("Expecting ',' or '}' delimiter")),
            }
        }
    }
}

pub fn parse_json_no_dups(text: &str) -> Result<Val, JsonErr> {
    let mut sc = JsonScanner::new(text);
    let val = sc.parse_val(0)?;
    sc.skip_ws();
    if sc.peek().is_some() {
        return Err(sc.err_syn("Extra data"));
    }
    Ok(val)
}

// =========================================================================
// Strict YAML-subset parser
// =========================================================================

#[derive(Debug, Clone)]
struct LogicalLine {
    line_no: usize,
    indent: usize,
    text: String,
    block_scalar: Option<String>,
    has_block_scalar: bool,
}

fn is_seq_line(text: &str) -> bool {
    text == "-" || text.starts_with("- ")
}

fn starts_single_quote(chars: &[char], idx: usize, in_flow: bool) -> bool {
    if idx == 0 {
        return true;
    }
    let prev = chars[idx - 1];
    prev.is_whitespace() || (in_flow && matches!(prev, '[' | ':' | ',' | '{'))
}

fn check_unsupported_token_prefix(token: &str, line_no: usize, context: &str) -> Result<(), ConfigExtractError> {
    if token.starts_with('&') {
        return Err(ConfigExtractError::new(format!(
            "YAML parse error at line {line_no}: unsupported YAML anchor '&' in {context}"
        )));
    }
    if token.starts_with('*') {
        return Err(ConfigExtractError::new(format!(
            "YAML parse error at line {line_no}: unsupported YAML alias '*' in {context}"
        )));
    }
    if token.starts_with('!') {
        return Err(ConfigExtractError::new(format!(
            "YAML parse error at line {line_no}: unsupported YAML tag '!' in {context}"
        )));
    }
    Ok(())
}

fn decode_double_quoted(raw: &str, line_no: usize) -> Result<String, ConfigExtractError> {
    let chars: Vec<char> = raw.chars().collect();
    let end = chars.len().saturating_sub(1);
    let mut out = String::new();
    let mut i = 1usize;
    while i < end {
        let ch = chars[i];
        if ch != '\\' {
            out.push(ch);
            i += 1;
            continue;
        }
        if i + 1 >= end {
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {line_no}: incomplete escape sequence"
            )));
        }
        let esc = chars[i + 1];
        match esc {
            '"' => {
                out.push('"');
                i += 2;
            }
            '\\' => {
                out.push('\\');
                i += 2;
            }
            '/' => {
                out.push('/');
                i += 2;
            }
            'b' => {
                out.push('\x08');
                i += 2;
            }
            'f' => {
                out.push('\x0c');
                i += 2;
            }
            'n' => {
                out.push('\n');
                i += 2;
            }
            'r' => {
                out.push('\r');
                i += 2;
            }
            't' => {
                out.push('\t');
                i += 2;
            }
            ' ' => {
                out.push(' ');
                i += 2;
            }
            '0' => {
                out.push('\0');
                i += 2;
            }
            'u' => {
                if i + 6 > end {
                    return Err(ConfigExtractError::new(format!(
                        "YAML parse error at line {line_no}: incomplete \\u escape"
                    )));
                }
                let hex_part: String = chars[i + 2..i + 6].iter().collect();
                let code = u32::from_str_radix(&hex_part, 16)
                    .ok()
                    .and_then(char::from_u32)
                    .ok_or_else(|| {
                        ConfigExtractError::new(format!(
                            "YAML parse error at line {line_no}: invalid \\u escape {}",
                            py_repr(&hex_part)
                        ))
                    })?;
                out.push(code);
                i += 6;
            }
            _ => {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {line_no}: unsupported escape '\\{esc}'"
                )));
            }
        }
    }
    Ok(out)
}

fn decode_single_quoted(raw: &str) -> String {
    let chars: Vec<char> = raw.chars().collect();
    if chars.len() < 2 {
        return String::new();
    }
    let inner: String = chars[1..chars.len() - 1].iter().collect();
    inner.replace("''", "'")
}

fn consume_quoted_chars(chars: &[char], start: usize, line_no: usize) -> Result<(String, usize), ConfigExtractError> {
    let quote = chars[start];
    let n = chars.len();
    let mut i = start + 1;
    if quote == '"' {
        while i < n {
            let ch = chars[i];
            if ch == '\\' {
                i += 2;
                continue;
            }
            if ch == '"' {
                let raw: String = chars[start..=i].iter().collect();
                return Ok((decode_double_quoted(&raw, line_no)?, i + 1));
            }
            i += 1;
        }
    } else {
        while i < n {
            if chars[i] == '\'' {
                if i + 1 < n && chars[i + 1] == '\'' {
                    i += 2;
                    continue;
                }
                let raw: String = chars[start..=i].iter().collect();
                return Ok((decode_single_quoted(&raw), i + 1));
            }
            i += 1;
        }
    }
    Err(ConfigExtractError::new(format!(
        "YAML parse error at line {line_no}: unclosed quoted string"
    )))
}

fn find_mapping_colon(text: &str, line_no: usize) -> Result<Option<usize>, ConfigExtractError> {
    let chars: Vec<char> = text.chars().collect();
    let n = chars.len();
    if n == 0 {
        return Ok(None);
    }
    if matches!(chars[0], '"' | '\'') {
        let (_k, mut j) = consume_quoted_chars(&chars, 0, line_no)?;
        while j < n && chars[j] == ' ' {
            j += 1;
        }
        if j < n && chars[j] == ':' {
            return Ok(Some(byte_idx_at_char(text, j)));
        }
        return Ok(None);
    }
    let mut in_single = false;
    let mut in_double = false;
    let mut b_depth = 0usize;
    let mut c_depth = 0usize;
    let mut i = 0usize;
    while i < n {
        let ch = chars[i];
        if in_single {
            if ch == '\'' {
                if i + 1 < n && chars[i + 1] == '\'' {
                    i += 2;
                    continue;
                }
                in_single = false;
            }
        } else if in_double {
            if ch == '\\' {
                i += 2;
                continue;
            }
            if ch == '"' {
                in_double = false;
            }
        } else if ch == '\'' && starts_single_quote(&chars, i, b_depth > 0 || c_depth > 0) {
            in_single = true;
        } else if ch == '"' {
            in_double = true;
        } else if ch == '[' {
            b_depth += 1;
        } else if ch == ']' {
            b_depth = b_depth.saturating_sub(1);
        } else if ch == '{' {
            c_depth += 1;
        } else if ch == '}' {
            c_depth = c_depth.saturating_sub(1);
        } else if ch == ':'
            && b_depth == 0
            && c_depth == 0
            && (i + 1 == n || chars[i + 1].is_whitespace())
        {
            return Ok(Some(byte_idx_at_char(text, i)));
        }
        i += 1;
    }
    Ok(None)
}

fn byte_idx_at_char(s: &str, char_idx: usize) -> usize {
    s.char_indices()
        .nth(char_idx)
        .map_or(s.len(), |(b, _)| b)
}

fn at_value_start(prefix: &str, line_no: usize) -> Result<bool, ConfigExtractError> {
    let mut s = prefix.trim_start_matches(' ');
    while is_seq_line(s) {
        s = s[1..].trim_start_matches(' ');
    }
    if s.is_empty() {
        return Ok(true);
    }
    let sr = s.trim_end_matches(' ');
    if sr.ends_with(':') && s.len() > sr.len() {
        return Ok(find_mapping_colon(sr, line_no)? == Some(sr.len() - 1));
    }
    Ok(false)
}

fn strip_yaml_comment(
    line: &str,
    line_no: usize,
    in_flow: bool,
) -> Result<(String, isize, isize), ConfigExtractError> {
    let chars: Vec<char> = line.chars().collect();
    let n = chars.len();
    let mut in_single = false;
    let mut in_double = false;
    let mut bracket_depth = 0isize;
    let mut brace_depth = 0isize;
    let mut flow_active = in_flow;
    let mut cut_byte = line.len();
    let mut i = 0usize;
    while i < n {
        let ch = chars[i];
        if in_single {
            if ch == '\'' {
                if i + 1 < n && chars[i + 1] == '\'' {
                    i += 2;
                    continue;
                }
                in_single = false;
            }
        } else if in_double {
            if ch == '\\' {
                if i + 1 >= n {
                    return Err(ConfigExtractError::new(format!(
                        "YAML parse error at line {line_no}: trailing backslash in double-quoted string"
                    )));
                }
                i += 2;
                continue;
            }
            if ch == '"' {
                in_double = false;
            }
        } else if ch == '\'' && starts_single_quote(&chars, i, flow_active) {
            in_single = true;
        } else if ch == '"' {
            in_double = true;
        } else if ch == '['
            && (flow_active || at_value_start(&line[..byte_idx_at_char(line, i)], line_no)?)
        {
            flow_active = true;
            bracket_depth += 1;
        } else if ch == ']' && flow_active {
            bracket_depth -= 1;
            if !in_flow && bracket_depth == 0 && brace_depth == 0 {
                flow_active = false;
            }
        } else if ch == '{'
            && (flow_active || at_value_start(&line[..byte_idx_at_char(line, i)], line_no)?)
        {
            flow_active = true;
            brace_depth += 1;
        } else if ch == '}' && flow_active {
            brace_depth -= 1;
            if !in_flow && bracket_depth == 0 && brace_depth == 0 {
                flow_active = false;
            }
        } else if ch == '#' && (i == 0 || chars[i - 1].is_whitespace()) {
            cut_byte = byte_idx_at_char(line, i);
            break;
        }
        i += 1;
    }
    if in_single || in_double {
        return Err(ConfigExtractError::new(format!(
            "YAML parse error at line {line_no}: unclosed quoted string"
        )));
    }
    Ok((
        line[..cut_byte].trim_end().to_string(),
        bracket_depth,
        brace_depth,
    ))
}

fn has_colon_ws(s: &str) -> bool {
    let chars: Vec<char> = s.chars().collect();
    for i in 0..chars.len().saturating_sub(1) {
        if chars[i] == ':' && chars[i + 1].is_whitespace() {
            return true;
        }
    }
    false
}

fn parse_scalar(raw: &str, line_no: usize) -> Result<Val, ConfigExtractError> {
    let s = raw.trim();
    if s.is_empty() {
        return Ok(Val::Null);
    }
    if s.starts_with('"') || s.starts_with('\'') {
        let chars: Vec<char> = s.chars().collect();
        let (val, end) = consume_quoted_chars(&chars, 0, line_no)?;
        let rest: String = chars[end..].iter().collect();
        let rest_trim = rest.trim();
        if !rest_trim.is_empty() {
            check_unsupported_token_prefix(rest_trim, line_no, "value")?;
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {line_no}: unexpected trailing text {} after quoted string",
                py_repr(rest_trim)
            )));
        }
        return Ok(Val::Str(val));
    }
    check_unsupported_token_prefix(s, line_no, "value")?;
    if has_colon_ws(s) {
        return Err(ConfigExtractError::new(format!(
            "YAML parse error at line {line_no}: ambiguous unquoted ': ' inside scalar value {}",
            py_repr(s)
        )));
    }
    if matches!(s, "null" | "Null" | "NULL" | "~") {
        return Ok(Val::Null);
    }
    if matches!(s, "true" | "True" | "TRUE") {
        return Ok(Val::Bool(true));
    }
    if matches!(s, "false" | "False" | "FALSE") {
        return Ok(Val::Bool(false));
    }
    if is_valid_int_str(s) {
        if let Ok(n) = s.parse::<i128>() {
            return Ok(Val::Int(n));
        }
        if let Ok(f) = s.parse::<f64>() {
            return Ok(Val::Float(f));
        }
    }
    if is_valid_float_str(s) {
        if let Ok(f) = s.parse::<f64>() {
            return Ok(Val::Float(f));
        }
    }
    Ok(Val::Str(s.to_string()))
}

struct FlowParser {
    chars: Vec<char>,
    pos: usize,
    line_no: usize,
}

impl FlowParser {
    fn new(text: &str, line_no: usize) -> Self {
        Self {
            chars: text.chars().collect(),
            pos: 0,
            line_no,
        }
    }

    fn skip_ws(&mut self) {
        while self.pos < self.chars.len() && self.chars[self.pos].is_whitespace() {
            self.pos += 1;
        }
    }

    fn peek(&self) -> Option<char> {
        self.chars.get(self.pos).copied()
    }

    fn parse_full(&mut self) -> Result<Val, ConfigExtractError> {
        let v = self.parse_val("")?;
        self.skip_ws();
        if self.pos < self.chars.len() {
            let ch_s: String = [self.chars[self.pos]].into_iter().collect();
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {}: unexpected trailing character {}",
                self.line_no,
                py_repr(&ch_s)
            )));
        }
        Ok(v)
    }

    fn parse_val(&mut self, stop_chars: &str) -> Result<Val, ConfigExtractError> {
        self.skip_ws();
        let Some(ch) = self.peek() else {
            return Ok(Val::Null);
        };
        if ch == '[' {
            return self.parse_list();
        }
        if ch == '{' {
            return self.parse_dict();
        }
        if matches!(ch, '"' | '\'') {
            let (val, end) = consume_quoted_chars(&self.chars, self.pos, self.line_no)?;
            self.pos = end;
            return Ok(Val::Str(val));
        }
        let start = self.pos;
        while self.pos < self.chars.len() {
            let c = self.chars[self.pos];
            if stop_chars.contains(c) || matches!(c, '[' | ']' | '{' | '}') {
                break;
            }
            if c == '"' {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: unexpected quote inside unquoted value",
                    self.line_no
                )));
            }
            self.pos += 1;
        }
        let slice: String = self.chars[start..self.pos].iter().collect();
        parse_scalar(slice.trim(), self.line_no)
    }

    fn parse_list(&mut self) -> Result<Val, ConfigExtractError> {
        self.pos += 1;
        let mut items = Vec::new();
        loop {
            self.skip_ws();
            let Some(ch) = self.peek() else {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: unclosed '['",
                    self.line_no
                )));
            };
            if ch == ']' {
                self.pos += 1;
                return Ok(Val::List(items));
            }
            if ch == ',' {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: empty item before ',' in flow list",
                    self.line_no
                )));
            }
            items.push(self.parse_val(",]")?);
            self.skip_ws();
            let Some(nxt) = self.peek() else {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: unclosed '['",
                    self.line_no
                )));
            };
            if nxt == ',' {
                self.pos += 1;
            } else if nxt == ']' {
                self.pos += 1;
                return Ok(Val::List(items));
            } else {
                let nxt_s: String = [nxt].into_iter().collect();
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: expected ',' or ']' in flow list, got {}",
                    self.line_no,
                    py_repr(&nxt_s)
                )));
            }
        }
    }

    fn parse_dict_key(&mut self) -> Result<String, ConfigExtractError> {
        self.skip_ws();
        let Some(ch) = self.peek() else {
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {}: expected key in flow dict",
                self.line_no
            )));
        };
        if matches!(ch, '"' | '\'') {
            let (k, end) = consume_quoted_chars(&self.chars, self.pos, self.line_no)?;
            self.pos = end;
            return Ok(k);
        }
        let start = self.pos;
        while self.pos < self.chars.len()
            && !matches!(self.chars[self.pos], ':' | ',' | '{' | '}' | '[' | ']')
        {
            self.pos += 1;
        }
        let slice: String = self.chars[start..self.pos].iter().collect();
        let key_raw = slice.trim();
        if key_raw.is_empty() {
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {}: empty key in flow dict",
                self.line_no
            )));
        }
        check_unsupported_token_prefix(key_raw, self.line_no, "key")?;
        if key_raw == "<<" {
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {}: YAML merge key '<<' is not supported",
                self.line_no
            )));
        }
        Ok(key_raw.to_string())
    }

    fn parse_dict(&mut self) -> Result<Val, ConfigExtractError> {
        self.pos += 1;
        let mut out = Vec::new();
        let mut seen = HashSet::new();
        loop {
            self.skip_ws();
            let Some(ch) = self.peek() else {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: unclosed '{{'",
                    self.line_no
                )));
            };
            if ch == '}' {
                self.pos += 1;
                return Ok(Val::Map(out));
            }
            let key = self.parse_dict_key()?;
            self.skip_ws();
            if self.peek() != Some(':') {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: expected ':' after key {} in flow dict",
                    self.line_no,
                    py_repr(&key)
                )));
            }
            self.pos += 1;
            self.skip_ws();
            let val = if matches!(self.peek(), Some(',' | '}')) {
                Val::Null
            } else {
                self.parse_val(",}")?
            };
            if !seen.insert(key.clone()) {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: duplicate mapping key {}",
                    self.line_no,
                    py_repr(&key)
                )));
            }
            out.push((key, val));
            self.skip_ws();
            let Some(nxt) = self.peek() else {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: unclosed '{{'",
                    self.line_no
                )));
            };
            if nxt == ',' {
                self.pos += 1;
            } else if nxt == '}' {
                self.pos += 1;
                return Ok(Val::Map(out));
            } else {
                let nxt_s: String = [nxt].into_iter().collect();
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: expected ',' or '}}' in flow dict, got {}",
                    self.line_no,
                    py_repr(&nxt_s)
                )));
            }
        }
    }
}

fn parse_value(val_str: &str, line_no: usize) -> Result<Val, ConfigExtractError> {
    let s = val_str.trim();
    if s.is_empty() {
        return Ok(Val::Null);
    }
    check_unsupported_token_prefix(s, line_no, "value")?;
    if s.starts_with('[') || s.starts_with('{') {
        FlowParser::new(s, line_no).parse_full()
    } else {
        parse_scalar(s, line_no)
    }
}

fn split_mapping_kv(text: &str, line_no: usize) -> Result<(String, String), ConfigExtractError> {
    let Some(colon_idx) = find_mapping_colon(text, line_no)? else {
        return Err(ConfigExtractError::new(format!(
            "YAML parse error at line {line_no}: expected 'key: value' mapping entry, got {}",
            py_repr(text)
        )));
    };
    let key_raw = text[..colon_idx].trim();
    if key_raw.is_empty() {
        return Err(ConfigExtractError::new(format!(
            "YAML parse error at line {line_no}: empty mapping key"
        )));
    }
    let key = if key_raw.starts_with('"') || key_raw.starts_with('\'') {
        let chars: Vec<char> = key_raw.chars().collect();
        let (k, end) = consume_quoted_chars(&chars, 0, line_no)?;
        let rem: String = chars[end..].iter().collect();
        if !rem.trim().is_empty() {
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {line_no}: unexpected text after quoted key {}",
                py_repr(key_raw)
            )));
        }
        k
    } else {
        check_unsupported_token_prefix(key_raw, line_no, "key")?;
        if key_raw == "<<" {
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {line_no}: YAML merge key '<<' is not supported"
            )));
        }
        key_raw.to_string()
    };
    let val_raw = text[colon_idx + 1..].trim().to_string();
    Ok((key, val_raw))
}

fn check_no_tab_indent(raw: &str, line_no: usize) -> Result<usize, ConfigExtractError> {
    let mut spaces = 0usize;
    for ch in raw.chars() {
        if ch == ' ' {
            spaces += 1;
        } else if ch == '\t' {
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {line_no}: tabs are not allowed for YAML indentation"
            )));
        } else {
            break;
        }
    }
    Ok(spaces)
}

fn consume_block_scalar(
    raw_lines: &[(usize, &str)],
    start_idx: usize,
    parent_indent: usize,
    style: &str,
) -> Result<(String, usize), ConfigExtractError> {
    let chomp = if style.contains('-') {
        '-'
    } else if style.contains('+') {
        '+'
    } else {
        '\0'
    };
    let fold = style.starts_with('>');
    let mut collected: Vec<(usize, String)> = Vec::new();
    let mut block_indent: Option<usize> = None;
    let mut i = start_idx;

    while i < raw_lines.len() {
        let (ln, raw) = raw_lines[i];
        let cur_indent = check_no_tab_indent(raw, ln)?;
        if raw.trim().is_empty() {
            collected.push((0, String::new()));
            i += 1;
            continue;
        }
        if let Some(bi) = block_indent {
            if cur_indent < bi {
                break;
            }
            collected.push((cur_indent, raw[bi..].to_string()));
        } else {
            if cur_indent <= parent_indent {
                break;
            }
            block_indent = Some(cur_indent);
            collected.push((cur_indent, raw[cur_indent..].to_string()));
        }
        i += 1;
    }

    if chomp != '+' {
        while collected.last().is_some_and(|(_, l)| l.is_empty()) {
            collected.pop();
        }
    }
    if collected.is_empty() {
        return Ok((String::new(), i));
    }

    let mut body = if fold {
        let mut parts = Vec::with_capacity(collected.len());
        for (idx, (_, line)) in collected.iter().enumerate() {
            if idx == 0 {
                parts.push(line.clone());
            } else if line.is_empty() {
                parts.push("\n".to_string());
            } else if collected[idx - 1].1.is_empty() {
                parts.push(line.clone());
            } else {
                parts.push(format!(" {line}"));
            }
        }
        parts.join("")
    } else {
        collected
            .iter()
            .map(|(_, l)| l.as_str())
            .collect::<Vec<_>>()
            .join("\n")
    };
    if chomp == '\0' {
        body.push('\n');
    }
    Ok((body, i))
}

fn preprocess_documents(text: &str) -> Result<Vec<Vec<LogicalLine>>, ConfigExtractError> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let normalized = text.replace("\r\n", "\n").replace('\r', "\n");
    let raw_split: Vec<&str> = normalized.split('\n').collect();
    let raw_lines: Vec<(usize, &str)> = raw_split
        .into_iter()
        .enumerate()
        .map(|(idx, s)| (idx + 1, s))
        .collect();

    let mut docs: Vec<Vec<LogicalLine>> = Vec::new();
    let mut cur_doc: Vec<LogicalLine> = Vec::new();
    let mut in_doc = false;
    let mut after_end_marker = false;
    let mut saw_explicit_start = false;
    let mut i = 0usize;
    let n = raw_lines.len();

    while i < n {
        let (ln, raw) = raw_lines[i];
        check_no_tab_indent(raw, ln)?;
        let (cleaned, b_depth, c_depth) = strip_yaml_comment(raw, ln, false)?;
        let trimmed = cleaned.trim();
        if trimmed.is_empty() {
            i += 1;
            continue;
        }
        let indent = cleaned.len() - cleaned.trim_start_matches(' ').len();

        if indent == 0 && trimmed.starts_with('%') {
            let dir_tok = trimmed.split_whitespace().next().unwrap_or(trimmed);
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {ln}: YAML directives ({}) are not supported",
                py_repr(dir_tok)
            )));
        }

        if indent == 0 && (trimmed == "---" || trimmed.starts_with("--- ")) {
            if in_doc {
                docs.push(std::mem::take(&mut cur_doc));
            } else if saw_explicit_start {
                docs.push(Vec::new());
            }
            in_doc = true;
            saw_explicit_start = true;
            after_end_marker = false;
            let rest = trimmed[3..].trim();
            if !rest.is_empty() {
                cur_doc.push(LogicalLine {
                    line_no: ln,
                    indent: 0,
                    text: rest.to_string(),
                    block_scalar: None,
                    has_block_scalar: false,
                });
            }
            i += 1;
            continue;
        }

        if indent == 0 && (trimmed == "..." || trimmed.starts_with("... ")) {
            if trimmed != "..." {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {ln}: unexpected content after '...'"
                )));
            }
            if in_doc || saw_explicit_start {
                docs.push(std::mem::take(&mut cur_doc));
            }
            in_doc = false;
            saw_explicit_start = false;
            after_end_marker = true;
            i += 1;
            continue;
        }

        if after_end_marker {
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {ln}: unexpected content after '...' without '---'"
            )));
        }
        in_doc = true;

        // Multi-line flow collection
        if b_depth > 0 || c_depth > 0 {
            let start_ln = ln;
            let mut depth_b = b_depth;
            let mut depth_c = c_depth;
            let mut buf = vec![trimmed.to_string()];
            i += 1;
            while (depth_b > 0 || depth_c > 0) && i < n {
                let (nx_ln, nx_raw) = raw_lines[i];
                check_no_tab_indent(nx_raw, nx_ln)?;
                let (nx_clean, nb, nc) = strip_yaml_comment(nx_raw, nx_ln, true)?;
                let nx_trim = nx_clean.trim();
                let nx_lead = nx_clean.len() - nx_clean.trim_start_matches(' ').len();
                if (nx_trim == "---" || nx_trim == "...") && nx_lead == 0 {
                    return Err(ConfigExtractError::new(format!(
                        "YAML parse error at line {start_ln}: unclosed flow collection before {}",
                        py_repr(nx_trim)
                    )));
                }
                if !nx_trim.is_empty() {
                    buf.push(nx_trim.to_string());
                }
                depth_b += nb;
                depth_c += nc;
                if depth_b < 0 || depth_c < 0 {
                    return Err(ConfigExtractError::new(format!(
                        "YAML parse error at line {nx_ln}: mismatched closing bracket/brace"
                    )));
                }
                i += 1;
            }
            if depth_b != 0 || depth_c != 0 {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {start_ln}: unclosed '[' or '{{'"
                )));
            }
            cur_doc.push(LogicalLine {
                line_no: start_ln,
                indent,
                text: buf.join(" "),
                block_scalar: None,
                has_block_scalar: false,
            });
            continue;
        }

        // Block scalar header detection
        let mut block_match: Option<(&'static str, String, String)> = None;
        if !is_seq_line(trimmed) {
            if let Some(colon_idx) = find_mapping_colon(trimmed, ln)? {
                let val_part = trimmed[colon_idx + 1..].trim();
                if is_block_scalar_header(val_part) {
                    block_match = Some((
                        "map",
                        trimmed[..colon_idx + 1].to_string(),
                        val_part.to_string(),
                    ));
                }
            }
        } else {
            let after_dash = &trimmed[1..];
            let rest_after_dash = after_dash.trim_start_matches(' ');
            if is_block_scalar_header(rest_after_dash) {
                block_match = Some(("seq", "-".to_string(), rest_after_dash.to_string()));
            } else if let Some(colon_idx) = find_mapping_colon(rest_after_dash, ln)? {
                let val_part = rest_after_dash[colon_idx + 1..].trim();
                if is_block_scalar_header(val_part) {
                    let dash_ws_len = after_dash.len() - rest_after_dash.len();
                    let dash_ws = &after_dash[..dash_ws_len];
                    block_match = Some((
                        "seq_map",
                        format!("-{dash_ws}{}", &rest_after_dash[..colon_idx + 1]),
                        val_part.to_string(),
                    ));
                }
            }
        }

        if let Some((kind_b, head_b, style_b)) = block_match {
            let (scalar_text, next_i) = consume_block_scalar(&raw_lines, i + 1, indent, &style_b)?;
            cur_doc.push(LogicalLine {
                line_no: ln,
                indent,
                text: if kind_b == "seq" { "-".to_string() } else { head_b },
                block_scalar: Some(scalar_text),
                has_block_scalar: true,
            });
            i = next_i;
            continue;
        }

        cur_doc.push(LogicalLine {
            line_no: ln,
            indent,
            text: trimmed.to_string(),
            block_scalar: None,
            has_block_scalar: false,
        });
        i += 1;
    }

    if in_doc || saw_explicit_start {
        docs.push(cur_doc);
    }
    Ok(docs)
}

struct BlockYamlParser {
    lines: Vec<LogicalLine>,
    pos: usize,
}

impl BlockYamlParser {
    fn new(lines: Vec<LogicalLine>) -> Self {
        Self { lines, pos: 0 }
    }

    fn cur(&self) -> Option<&LogicalLine> {
        self.lines.get(self.pos)
    }

    fn parse_document(&mut self) -> Result<Val, ConfigExtractError> {
        if self.lines.is_empty() {
            return Ok(Val::Null);
        }
        let doc = self.parse_node()?;
        if let Some(rem) = self.cur() {
            return Err(ConfigExtractError::new(format!(
                "YAML parse error at line {}: unexpected indentation or trailing content",
                rem.line_no
            )));
        }
        Ok(doc)
    }

    fn parse_node(&mut self) -> Result<Val, ConfigExtractError> {
        let cur = self.cur().unwrap().clone();
        if is_seq_line(&cur.text) {
            return self.parse_sequence(cur.indent);
        }
        if find_mapping_colon(&cur.text, cur.line_no)?.is_some() {
            return self.parse_mapping(cur.indent);
        }
        if cur.has_block_scalar {
            self.pos += 1;
            return Ok(Val::Str(cur.block_scalar.unwrap_or_default()));
        }
        let val = parse_value(&cur.text, cur.line_no)?;
        self.pos += 1;
        if let Some(nxt) = self.cur() {
            if nxt.indent > cur.indent {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: unexpected indentation under scalar",
                    nxt.line_no
                )));
            }
        }
        Ok(val)
    }

    fn parse_sequence(&mut self, seq_indent: usize) -> Result<Val, ConfigExtractError> {
        let mut items = Vec::new();
        while let Some(cur) = self.cur().cloned() {
            if cur.indent < seq_indent {
                break;
            }
            if cur.indent > seq_indent {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: unexpected indentation in sequence",
                    cur.line_no
                )));
            }
            if !is_seq_line(&cur.text) {
                break;
            }
            if cur.has_block_scalar && cur.text[1..].trim().is_empty() {
                items.push(Val::Str(cur.block_scalar.unwrap_or_default()));
                self.pos += 1;
                continue;
            }
            let after_dash = &cur.text[1..];
            let rest = after_dash.trim_start_matches(' ');
            let spaces = after_dash.len() - rest.len();
            if rest.is_empty() {
                self.pos += 1;
                if let Some(nxt) = self.cur() {
                    if nxt.indent > seq_indent {
                        items.push(self.parse_node()?);
                    } else {
                        items.push(Val::Null);
                    }
                } else {
                    items.push(Val::Null);
                }
                continue;
            }
            let item_col = cur.indent + 1 + spaces;
            if is_seq_line(rest) {
                self.lines[self.pos] = LogicalLine {
                    line_no: cur.line_no,
                    indent: item_col,
                    text: rest.to_string(),
                    block_scalar: cur.block_scalar,
                    has_block_scalar: cur.has_block_scalar,
                };
                items.push(self.parse_sequence(item_col)?);
                continue;
            }
            if find_mapping_colon(rest, cur.line_no)?.is_some() {
                self.lines[self.pos] = LogicalLine {
                    line_no: cur.line_no,
                    indent: item_col,
                    text: rest.to_string(),
                    block_scalar: cur.block_scalar,
                    has_block_scalar: cur.has_block_scalar,
                };
                items.push(self.parse_mapping(item_col)?);
                continue;
            }
            let val = parse_value(rest, cur.line_no)?;
            self.pos += 1;
            if let Some(nxt) = self.cur() {
                if nxt.indent > seq_indent {
                    return Err(ConfigExtractError::new(format!(
                        "YAML parse error at line {}: unexpected indentation after sequence scalar",
                        nxt.line_no
                    )));
                }
            }
            items.push(val);
        }
        Ok(Val::List(items))
    }

    fn parse_mapping(&mut self, map_indent: usize) -> Result<Val, ConfigExtractError> {
        let mut out = Vec::new();
        let mut seen = HashSet::new();
        while let Some(cur) = self.cur().cloned() {
            if cur.indent < map_indent {
                break;
            }
            if cur.indent > map_indent {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: unexpected indentation in mapping",
                    cur.line_no
                )));
            }
            if is_seq_line(&cur.text) {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: unexpected sequence item inside mapping",
                    cur.line_no
                )));
            }
            let (key, val_raw) = split_mapping_kv(&cur.text, cur.line_no)?;
            if !seen.insert(key.clone()) {
                return Err(ConfigExtractError::new(format!(
                    "YAML parse error at line {}: duplicate mapping key {}",
                    cur.line_no,
                    py_repr(&key)
                )));
            }
            if cur.has_block_scalar {
                out.push((key, Val::Str(cur.block_scalar.unwrap_or_default())));
                self.pos += 1;
                continue;
            }
            if val_raw.is_empty() {
                self.pos += 1;
                if let Some(nxt) = self.cur().cloned() {
                    if nxt.indent > map_indent {
                        out.push((key, self.parse_node()?));
                    } else if nxt.indent == map_indent && is_seq_line(&nxt.text) {
                        out.push((key, self.parse_sequence(map_indent)?));
                    } else {
                        out.push((key, Val::Null));
                    }
                } else {
                    out.push((key, Val::Null));
                }
            } else {
                let val = parse_value(&val_raw, cur.line_no)?;
                out.push((key, val));
                self.pos += 1;
                if let Some(nxt) = self.cur() {
                    if nxt.indent > map_indent {
                        return Err(ConfigExtractError::new(format!(
                            "YAML parse error at line {}: unexpected indentation after scalar value",
                            nxt.line_no
                        )));
                    }
                }
            }
        }
        Ok(Val::Map(out))
    }
}

pub fn parse_yaml_docs(text: &str) -> Result<Vec<Val>, ConfigExtractError> {
    let docs = preprocess_documents(text)?;
    let mut out = Vec::with_capacity(docs.len());
    for doc_lines in docs {
        out.push(BlockYamlParser::new(doc_lines).parse_document()?);
    }
    Ok(out)
}

// Ported from the deleted Python-internal `parse_yaml_docs` tests (tests/test_config_extract.py,
// YamlSubsetParserTest, Issue #137 P2a). Expected values are the Python `repr()` of the parse result that
// the deleted Python parser produced and the Python test asserted; `Val::py_repr` renders the same form.
#[cfg(test)]
mod tests {
    use super::*;

    fn docs_repr(text: &str) -> String {
        match parse_yaml_docs(text) {
            Ok(docs) => Val::List(docs).py_repr(),
            Err(e) => panic!("unexpected YAML error for {text:?}: {e}"),
        }
    }

    fn yaml_err(text: &str) -> String {
        match parse_yaml_docs(text) {
            Ok(docs) => panic!("expected a YAML error for {text:?}, got {}", Val::List(docs).py_repr()),
            Err(e) => e.0,
        }
    }

    #[test]
    fn empty_and_comments_only() {
        assert_eq!(
            docs_repr(""),
            "[]"
        );
        assert_eq!(
            docs_repr("   \n# comment\n\n  # another\n"),
            "[]"
        );
    }

    #[test]
    fn scalars_and_comments_preservation() {
        assert_eq!(
            docs_repr("# leading comment\nstr_plain: nginx:1.25 # inline comment\nstr_hash_nospace: foo#bar\nstr_double: \"hello # not comment \\\"quoted\\\"\\n\"\nstr_single: 'it''s # also literal'\nint_pos: 42\nint_zero: 0\nint_neg: -7\nbool_t: true\nbool_f: false\nnull_kw: null\nnull_tilde: ~\nnull_empty:\n"),
            "[{'str_plain': 'nginx:1.25', 'str_hash_nospace': 'foo#bar', 'str_double': 'hello # not comment \"quoted\"\\n', 'str_single': \"it's # also literal\", 'int_pos': 42, 'int_zero': 0, 'int_neg': -7, 'bool_t': True, 'bool_f': False, 'null_kw': None, 'null_tilde': None, 'null_empty': None}]"
        );
    }

    #[test]
    fn nested_mappings_sequences_and_flow_collections() {
        assert_eq!(
            docs_repr("---\nname: demo\nsame_indent_seq:\n- \"80:80\"\n- \"443:443\"\nindented_seq:\n  - name: web\n    ports:\n    - containerPort: 8080\n  - name: worker\n    env: {LOG_LEVEL: info, RETRIES: 3}\nflow_list: [1, true, null, \"a, b\", [2, 3]]\nmultiline_flow: {\n  a: [10, 20],\n  b: \"x: y\"\n}\nnested_lists:\n  -\n    - alpha\n    - beta\n...\n---\nsecond: doc\n"),
            "[{'name': 'demo', 'same_indent_seq': ['80:80', '443:443'], 'indented_seq': [{'name': 'web', 'ports': [{'containerPort': 8080}]}, {'name': 'worker', 'env': {'LOG_LEVEL': 'info', 'RETRIES': 3}}], 'flow_list': [1, True, None, 'a, b', [2, 3]], 'multiline_flow': {'a': [10, 20], 'b': 'x: y'}, 'nested_lists': [['alpha', 'beta']]}, {'second': 'doc'}]"
        );
    }

    #[test]
    fn block_scalars() {
        assert_eq!(
            docs_repr("script: |\n  echo hi\n  echo bye\nfolded: >-\n  one\n  two\n"),
            "[{'script': 'echo hi\\necho bye\\n', 'folded': 'one two'}]"
        );
    }

    #[test]
    fn quoted_special_tokens_allowed() {
        assert_eq!(
            docs_repr("a: \"&anchor\"\nb: \"*alias\"\nc: \"!tag\"\n\"<<\": literal\n"),
            "[{'a': '&anchor', 'b': '*alias', 'c': '!tag', '<<': 'literal'}]"
        );
    }

    #[test]
    fn rejects_unsupported_yaml_constructs_with_line_numbers() {
        assert!(yaml_err("a: 1\nbase: &anc\n  x: 2\n").contains("line 2"));
        assert!(yaml_err("x: &anc 42\n").contains("line 1"));
        assert!(yaml_err("a: 1\nb: *anc\n").contains("line 2"));
        assert!(yaml_err("items:\n  - ok\n  - *anc\n").contains("line 3"));
        assert!(yaml_err("secret: !vault foo\n").contains("line 1"));
        assert!(yaml_err("num: !!str 123\n").contains("line 1"));
        assert!(yaml_err("a: 1\n<<: *base\n").contains("line 2"));
        assert!(yaml_err("a: {<<: {x: 1}}\n").contains("line 1"));
        assert!(yaml_err("a:\n\tb: 1\n").contains("line 2"));
        assert!(yaml_err("a: \"hello\n").contains("line 1"));
        assert!(yaml_err("a: [1, 2\n").contains("line 1"));
        assert!(yaml_err("a: 1\n...\nb: 2\n").contains("line 3"));
        assert!(yaml_err("a: 1\na: 2\n").contains("line 2"));
        assert!(yaml_err("a:\n    b: 1\n  c: 2\n").contains("line 3"));
    }

    #[test]
    fn plain_scalar_brackets_do_not_swallow_keys() {
        assert_eq!(
            docs_repr("plain_bracket: echo [hello\nplain_brace: echo {world\nseq_plain:\n  - echo [item\n  - [1, 2\n    ]\n  - env: {\n      K: \"v [\"\n    }\n"),
            "[{'plain_bracket': 'echo [hello', 'plain_brace': 'echo {world', 'seq_plain': ['echo [item', [1, 2], {'env': {'K': 'v ['}}]}]"
        );
    }

    #[test]
    fn bom_apostrophes_and_ambiguous_colons() {
        assert_eq!(
            docs_repr("\u{feff}msg: don't stop # trailing comment\ndon't: 1\nquoted_single: 'it''s # not a comment'\nflow_items: [don't, won't, 'can''t # keep', 'x']\nquoted_colon: \"a: b: c\"\nsingle_colon: 'x: y: z'\nblock_colon: |\n  echo a: b\n"),
            "[{'msg': \"don't stop\", \"don't\": 1, 'quoted_single': \"it's # not a comment\", 'flow_items': [\"don't\", \"won't\", \"can't # keep\", 'x'], 'quoted_colon': 'a: b: c', 'single_colon': 'x: y: z', 'block_colon': 'echo a: b\\n'}]"
        );
        yaml_err("a: b: c\n");
        yaml_err("items:\n  - a: b: c\n");
        yaml_err("items: [a: b]\n");
        yaml_err("obj: {a: b: c}\n");
    }

    #[test]
    fn block_scalar_inside_sequence_mapping_items() {
        assert_eq!(
            docs_repr("items:\n  - name: first\n    script: |\n      echo one\n      echo two\n  - script: |\n      echo alpha\n      echo beta\n    name: second\n  - script: >-\n      line1\n      line2\n  - |\n    raw seq scalar\n  - empty: |\n  - tail: ok\n"),
            "[{'items': [{'name': 'first', 'script': 'echo one\\necho two\\n'}, {'script': 'echo alpha\\necho beta\\n', 'name': 'second'}, {'script': 'line1 line2'}, 'raw seq scalar\\n', {'empty': ''}, {'tail': 'ok'}]}]"
        );
        yaml_err("items:\n  - script: |\n      ok\n    bad: &anc 1\n");
        yaml_err("items:\n  - script: |\n      ok\n    bad: a: b\n");
    }

}
