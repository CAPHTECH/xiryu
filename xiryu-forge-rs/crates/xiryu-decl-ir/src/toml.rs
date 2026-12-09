//! Zero-dependency strict TOML parser preserving key insertion order.

use std::collections::HashSet;
use std::fmt;

#[derive(Debug, Clone, PartialEq)]
pub enum TomlVal {
    Table(Vec<(String, TomlVal)>),
    Array(Vec<TomlVal>),
    Str(String),
    Int(i64),
    Float(f64),
    Bool(bool),
}

impl TomlVal {
    pub fn as_table(&self) -> Option<&[(String, TomlVal)]> {
        match self {
            TomlVal::Table(entries) => Some(entries),
            _ => None,
        }
    }

    pub fn as_table_mut(&mut self) -> Option<&mut Vec<(String, TomlVal)>> {
        match self {
            TomlVal::Table(entries) => Some(entries),
            _ => None,
        }
    }

    pub fn as_array(&self) -> Option<&[TomlVal]> {
        match self {
            TomlVal::Array(items) => Some(items),
            _ => None,
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            TomlVal::Str(s) => Some(s.as_str()),
            _ => None,
        }
    }

    pub fn as_int(&self) -> Option<i64> {
        match self {
            TomlVal::Int(n) => Some(*n),
            _ => None,
        }
    }

    pub fn as_bool(&self) -> Option<bool> {
        match self {
            TomlVal::Bool(b) => Some(*b),
            _ => None,
        }
    }

    pub fn type_name(&self) -> &'static str {
        match self {
            TomlVal::Table(_) => "dict",
            TomlVal::Array(_) => "list",
            TomlVal::Str(_) => "str",
            TomlVal::Int(_) => "int",
            TomlVal::Float(_) => "float",
            TomlVal::Bool(_) => "bool",
        }
    }

    pub fn get(&self, key: &str) -> Option<&TomlVal> {
        match self {
            TomlVal::Table(entries) => entries.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }
}

pub fn table_set(entries: &mut Vec<(String, TomlVal)>, key: String, val: TomlVal) {
    if let Some((_, slot)) = entries.iter_mut().find(|(k, _)| k == &key) {
        *slot = val;
    } else {
        entries.push((key, val));
    }
}

#[derive(Debug, Clone)]
pub struct TomlError {
    pub line: usize,
    pub msg: String,
}

impl fmt::Display for TomlError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "TOML parse error at line {}: {}", self.line, self.msg)
    }
}

impl std::error::Error for TomlError {}

pub fn parse_toml(input: &str) -> Result<TomlVal, TomlError> {
    let mut p = Parser::new(input);
    p.parse_doc()
}

struct Parser<'a> {
    src: &'a str,
    b: &'a [u8],
    pos: usize,
    line: usize,
    explicit_tables: HashSet<Vec<String>>,
    implicit_tables: HashSet<Vec<String>>,
    dotted_tables: HashSet<Vec<String>>,
    aot_paths: HashSet<Vec<String>>,
    closed_tables: HashSet<Vec<String>>,
}

impl<'a> Parser<'a> {
    fn new(src: &'a str) -> Self {
        Self {
            src,
            b: src.as_bytes(),
            pos: 0,
            line: 1,
            explicit_tables: HashSet::new(),
            implicit_tables: HashSet::new(),
            dotted_tables: HashSet::new(),
            aot_paths: HashSet::new(),
            closed_tables: HashSet::new(),
        }
    }

    fn err<T>(&self, msg: impl Into<String>) -> Result<T, TomlError> {
        Err(TomlError {
            line: self.line,
            msg: msg.into(),
        })
    }

    fn eof(&self) -> bool {
        self.pos >= self.b.len()
    }

    fn peek(&self) -> Option<u8> {
        self.b.get(self.pos).copied()
    }

    fn starts_with(&self, pat: &[u8]) -> bool {
        self.b[self.pos..].starts_with(pat)
    }

    fn skip_ws(&mut self) {
        while let Some(c) = self.peek() {
            if c == b' ' || c == b'\t' {
                self.pos += 1;
            } else {
                break;
            }
        }
    }

    fn skip_comment(&mut self) -> Result<(), TomlError> {
        if self.peek() == Some(b'#') {
            self.pos += 1;
            while let Some(c) = self.peek() {
                if c == b'\n' || c == b'\r' {
                    break;
                }
                if (c < 0x20 && c != b'\t') || c == 0x7F {
                    return self.err(format!("control character 0x{c:02X} in comment"));
                }
                self.pos += 1;
            }
        }
        Ok(())
    }

    fn expect_newline_or_eof(&mut self) -> Result<(), TomlError> {
        self.skip_ws();
        self.skip_comment()?;
        match self.peek() {
            None => Ok(()),
            Some(b'\n') => {
                self.pos += 1;
                self.line += 1;
                Ok(())
            }
            Some(b'\r') => {
                if self.b.get(self.pos + 1) == Some(&b'\n') {
                    self.pos += 2;
                    self.line += 1;
                    Ok(())
                } else {
                    self.err("bare CR without LF")
                }
            }
            Some(c) => self.err(format!("unexpected trailing character {:?}", c as char)),
        }
    }

    fn skip_ws_newlines_comments(&mut self) -> Result<(), TomlError> {
        loop {
            self.skip_ws();
            self.skip_comment()?;
            match self.peek() {
                Some(b'\n') => {
                    self.pos += 1;
                    self.line += 1;
                }
                Some(b'\r') if self.b.get(self.pos + 1) == Some(&b'\n') => {
                    self.pos += 2;
                    self.line += 1;
                }
                Some(b'\r') => return self.err("bare CR without LF"),
                _ => break,
            }
        }
        Ok(())
    }

    fn parse_doc(&mut self) -> Result<TomlVal, TomlError> {
        let mut root = TomlVal::Table(Vec::new());
        let mut cur_path: Vec<String> = Vec::new();
        loop {
            self.skip_ws_newlines_comments()?;
            if self.eof() {
                break;
            }
            if self.starts_with(b"[[") {
                self.pos += 2;
                self.skip_ws();
                let keys = self.parse_key_path()?;
                self.skip_ws();
                if !self.starts_with(b"]]") {
                    return self.err("expected ']]' after array-of-tables header");
                }
                self.pos += 2;
                self.expect_newline_or_eof()?;
                self.insert_aot(&mut root, &keys)?;
                cur_path = keys;
            } else if self.peek() == Some(b'[') {
                self.pos += 1;
                self.skip_ws();
                let keys = self.parse_key_path()?;
                self.skip_ws();
                if self.peek() != Some(b']') {
                    return self.err("expected ']' after table header");
                }
                self.pos += 1;
                self.expect_newline_or_eof()?;
                self.insert_table_header(&mut root, &keys)?;
                cur_path = keys;
            } else {
                let keys = self.parse_key_path()?;
                self.skip_ws();
                if self.peek() != Some(b'=') {
                    return self.err("expected '=' after key");
                }
                self.pos += 1;
                self.skip_ws();
                let val = self.parse_value(&mut Vec::new())?;
                self.expect_newline_or_eof()?;
                self.insert_key_val(&mut root, &cur_path, &keys, val)?;
            }
        }
        Ok(root)
    }

    fn parse_key_path(&mut self) -> Result<Vec<String>, TomlError> {
        let mut parts = Vec::new();
        loop {
            self.skip_ws();
            let part = self.parse_simple_key()?;
            parts.push(part);
            self.skip_ws();
            if self.peek() == Some(b'.') {
                self.pos += 1;
            } else {
                break;
            }
        }
        Ok(parts)
    }

    fn parse_simple_key(&mut self) -> Result<String, TomlError> {
        match self.peek() {
            Some(b'"') => self.parse_basic_string(),
            Some(b'\'') => self.parse_literal_string(),
            _ => {
                let start = self.pos;
                while let Some(c) = self.peek() {
                    if c.is_ascii_alphanumeric() || c == b'_' || c == b'-' {
                        self.pos += 1;
                    } else {
                        break;
                    }
                }
                if self.pos == start {
                    return self.err("expected key");
                }
                Ok(self.src[start..self.pos].to_string())
            }
        }
    }

    fn parse_basic_string(&mut self) -> Result<String, TomlError> {
        if self.starts_with(b"\"\"\"") {
            return self.parse_multiline_basic_string();
        }
        self.pos += 1;
        let mut out = String::new();
        while !self.eof() {
            let c = self.peek().unwrap();
            if c == b'"' {
                self.pos += 1;
                return Ok(out);
            }
            if c == b'\n' || c == b'\r' || (c < 0x20 && c != b'\t') || c == 0x7F {
                return self.err("invalid control character or newline in basic string");
            }
            if c == b'\\' {
                self.pos += 1;
                out.push(self.parse_escape()?);
            } else {
                let ch = self.next_char()?;
                out.push(ch);
            }
        }
        self.err("unterminated basic string")
    }

    fn parse_multiline_basic_string(&mut self) -> Result<String, TomlError> {
        self.pos += 3;
        // TOML trims an immediate newline after opening delimiter.
        if self.peek() == Some(b'\n') {
            self.pos += 1;
            self.line += 1;
        } else if self.starts_with(b"\r\n") {
            self.pos += 2;
            self.line += 1;
        }
        let mut out = String::new();
        while !self.eof() {
            if self.starts_with(b"\"\"\"") {
                let mut q = 0usize;
                while self.b.get(self.pos + q) == Some(&b'"') && q < 6 {
                    q += 1;
                }
                if q <= 5 {
                    for _ in 0..(q - 3) {
                        out.push('"');
                    }
                    self.pos += q;
                    return Ok(out);
                } else {
                    return self.err("too many consecutive quotes in multiline basic string");
                }
            }
            let c = self.peek().unwrap();
            if c == b'\\' {
                self.pos += 1;
                // Line-ending backslash trims whitespace and newlines.
                let mut look = self.pos;
                while let Some(&lc) = self.b.get(look) {
                    if lc == b' ' || lc == b'\t' {
                        look += 1;
                    } else {
                        break;
                    }
                }
                let is_line_trim = match self.b.get(look) {
                    Some(b'\n') => true,
                    Some(b'\r') if self.b.get(look + 1) == Some(&b'\n') => true,
                    _ => false,
                };
                if is_line_trim {
                    while !self.eof() {
                        match self.peek() {
                            Some(b' ' | b'\t') => self.pos += 1,
                            Some(b'\n') => {
                                self.pos += 1;
                                self.line += 1;
                            }
                            Some(b'\r') if self.starts_with(b"\r\n") => {
                                self.pos += 2;
                                self.line += 1;
                            }
                            _ => break,
                        }
                    }
                } else {
                    out.push(self.parse_escape()?);
                }
            } else if c == b'\n' {
                self.pos += 1;
                self.line += 1;
                out.push('\n');
            } else if self.starts_with(b"\r\n") {
                self.pos += 2;
                self.line += 1;
                out.push('\n');
            } else if (c < 0x20 && c != b'\t') || c == 0x7F {
                return self.err(format!("control character 0x{c:02X} in multiline string"));
            } else {
                let ch = self.next_char()?;
                out.push(ch);
            }
        }
        self.err("unterminated multiline basic string")
    }

    fn parse_literal_string(&mut self) -> Result<String, TomlError> {
        if self.starts_with(b"'''") {
            self.pos += 3;
            if self.peek() == Some(b'\n') {
                self.pos += 1;
                self.line += 1;
            } else if self.starts_with(b"\r\n") {
                self.pos += 2;
                self.line += 1;
            }
            let mut out = String::new();
            while !self.eof() {
                if self.starts_with(b"'''") {
                    let mut q = 0usize;
                    while self.b.get(self.pos + q) == Some(&b'\'') && q < 6 {
                        q += 1;
                    }
                    if q <= 5 {
                        for _ in 0..(q - 3) {
                            out.push('\'');
                        }
                        self.pos += q;
                        return Ok(out);
                    } else {
                        return self.err("too many consecutive quotes in multiline literal string");
                    }
                }
                let c = self.peek().unwrap();
                if c == b'\n' {
                    self.pos += 1;
                    self.line += 1;
                    out.push('\n');
                } else if self.starts_with(b"\r\n") {
                    self.pos += 2;
                    self.line += 1;
                    out.push('\n');
                } else if (c < 0x20 && c != b'\t') || c == 0x7F {
                    return self.err(format!("control character 0x{c:02X} in literal string"));
                } else {
                    let ch = self.next_char()?;
                    out.push(ch);
                }
            }
            return self.err("unterminated multiline literal string");
        }
        self.pos += 1;
        let start = self.pos;
        while let Some(c) = self.peek() {
            if c == b'\'' {
                let s = self.src[start..self.pos].to_string();
                self.pos += 1;
                return Ok(s);
            }
            if c == b'\n' || c == b'\r' || (c < 0x20 && c != b'\t') || c == 0x7F {
                return self.err("invalid control character or newline in literal string");
            }
            self.pos += 1;
        }
        self.err("unterminated literal string")
    }

    fn parse_escape(&mut self) -> Result<char, TomlError> {
        let Some(c) = self.peek() else {
            return self.err("unexpected EOF in escape sequence");
        };
        self.pos += 1;
        match c {
            b'b' => Ok('\u{0008}'),
            b't' => Ok('\t'),
            b'n' => Ok('\n'),
            b'f' => Ok('\u{000C}'),
            b'r' => Ok('\r'),
            b'"' => Ok('"'),
            b'\\' => Ok('\\'),
            b'u' => self.parse_unicode_hex(4),
            b'U' => self.parse_unicode_hex(8),
            other => self.err(format!("unknown escape \\{}", other as char)),
        }
    }

    fn parse_unicode_hex(&mut self, digits: usize) -> Result<char, TomlError> {
        if self.pos + digits > self.b.len() {
            return self.err("truncated unicode escape");
        }
        let hex = &self.src[self.pos..self.pos + digits];
        self.pos += digits;
        let code = u32::from_str_radix(hex, 16)
            .map_err(|_| TomlError { line: self.line, msg: format!("invalid unicode escape {hex:?}") })?;
        char::from_u32(code).ok_or_else(|| TomlError {
            line: self.line,
            msg: format!("invalid unicode scalar 0x{code:X}"),
        })
    }

    fn next_char(&mut self) -> Result<char, TomlError> {
        let s = &self.src[self.pos..];
        let ch = s.chars().next().ok_or_else(|| TomlError {
            line: self.line,
            msg: "unexpected EOF".to_string(),
        })?;
        self.pos += ch.len_utf8();
        Ok(ch)
    }

    fn parse_value(&mut self, _path_hint: &mut Vec<String>) -> Result<TomlVal, TomlError> {
        match self.peek() {
            Some(b'"') => self.parse_basic_string().map(TomlVal::Str),
            Some(b'\'') => self.parse_literal_string().map(TomlVal::Str),
            Some(b'[') => self.parse_array(),
            Some(b'{') => self.parse_inline_table(),
            Some(b't') if self.starts_word("true") => {
                self.pos += 4;
                Ok(TomlVal::Bool(true))
            }
            Some(b'f') if self.starts_word("false") => {
                self.pos += 5;
                Ok(TomlVal::Bool(false))
            }
            Some(_) => self.parse_number(),
            None => self.err("expected value"),
        }
    }

    fn starts_word(&self, kw: &str) -> bool {
        if !self.b[self.pos..].starts_with(kw.as_bytes()) {
            return false;
        }
        match self.b.get(self.pos + kw.len()) {
            None => true,
            Some(c) => !(c.is_ascii_alphanumeric() || *c == b'_'),
        }
    }

    fn parse_array(&mut self) -> Result<TomlVal, TomlError> {
        self.pos += 1;
        let mut items = Vec::new();
        loop {
            self.skip_ws_newlines_comments()?;
            if self.peek() == Some(b']') {
                self.pos += 1;
                return Ok(TomlVal::Array(items));
            }
            let val = self.parse_value(&mut Vec::new())?;
            items.push(val);
            self.skip_ws_newlines_comments()?;
            match self.peek() {
                Some(b',') => {
                    self.pos += 1;
                    self.skip_ws_newlines_comments()?;
                }
                Some(b']') => {
                    self.pos += 1;
                    return Ok(TomlVal::Array(items));
                }
                _ => return self.err("expected ',' or ']' in array"),
            }
        }
    }

    fn parse_inline_table(&mut self) -> Result<TomlVal, TomlError> {
        self.pos += 1;
        let mut entries: Vec<(String, TomlVal)> = Vec::new();
        let mut local_paths: HashSet<Vec<String>> = HashSet::new();
        let mut local_tables: HashSet<Vec<String>> = HashSet::new();
        self.skip_ws();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Ok(TomlVal::Table(entries));
        }
        loop {
            self.skip_ws();
            let keys = self.parse_key_path()?;
            self.skip_ws();
            if self.peek() != Some(b'=') {
                return self.err("expected '=' in inline table");
            }
            self.pos += 1;
            self.skip_ws();
            let val = self.parse_value(&mut Vec::new())?;
            Self::insert_dotted_into(&mut entries, &keys, val, &mut local_paths, &mut local_tables, self.line)?;
            self.skip_ws();
            match self.peek() {
                Some(b',') => {
                    self.pos += 1;
                    self.skip_ws();
                    if self.peek() == Some(b'}') {
                        return self.err("trailing comma not allowed in inline table");
                    }
                }
                Some(b'}') => {
                    self.pos += 1;
                    return Ok(TomlVal::Table(entries));
                }
                _ => return self.err("expected ',' or '}' in inline table"),
            }
        }
    }

    fn parse_number(&mut self) -> Result<TomlVal, TomlError> {
        let start = self.pos;
        while let Some(c) = self.peek() {
            if matches!(c, b'#' | b',' | b']' | b'}' | b' ' | b'\t' | b'\n' | b'\r') {
                break;
            }
            self.pos += 1;
        }
        let tok = &self.src[start..self.pos];
        if tok.is_empty() {
            return self.err("expected value");
        }
        if matches!(tok, "inf" | "+inf" | "-inf" | "nan" | "+nan" | "-nan") {
            let f = tok.replace("inf", "infinity");
            let parsed = f.parse::<f64>().map_err(|_| TomlError {
                line: self.line,
                msg: format!("invalid float {tok:?}"),
            })?;
            return Ok(TomlVal::Float(parsed));
        }
        if let Some(hex) = tok.strip_prefix("0x") {
            let clean = hex.replace('_', "");
            let v = i64::from_str_radix(&clean, 16)
                .map_err(|_| TomlError { line: self.line, msg: format!("invalid hex int {tok:?}") })?;
            return Ok(TomlVal::Int(v));
        }
        if let Some(oct) = tok.strip_prefix("0o") {
            let clean = oct.replace('_', "");
            let v = i64::from_str_radix(&clean, 8)
                .map_err(|_| TomlError { line: self.line, msg: format!("invalid oct int {tok:?}") })?;
            return Ok(TomlVal::Int(v));
        }
        if let Some(bin) = tok.strip_prefix("0b") {
            let clean = bin.replace('_', "");
            let v = i64::from_str_radix(&clean, 2)
                .map_err(|_| TomlError { line: self.line, msg: format!("invalid bin int {tok:?}") })?;
            return Ok(TomlVal::Int(v));
        }
        let clean = tok.replace('_', "");
        if tok.contains('.') || tok.contains('e') || tok.contains('E') {
            let f = clean
                .parse::<f64>()
                .map_err(|_| TomlError { line: self.line, msg: format!("invalid float {tok:?}") })?;
            return Ok(TomlVal::Float(f));
        }
        let iv = clean
            .parse::<i64>()
            .map_err(|_| TomlError { line: self.line, msg: format!("invalid integer or bare value {tok:?}") })?;
        Ok(TomlVal::Int(iv))
    }

    fn navigate_last_aot_aware<'v>(
        mut cur: &'v mut TomlVal,
        full_prefix: &[String],
        aot_paths: &HashSet<Vec<String>>,
        line: usize,
    ) -> Result<&'v mut TomlVal, TomlError> {
        for i in 0..full_prefix.len() {
            let sub = &full_prefix[..=i];
            let k = &full_prefix[i];
            let entries = cur.as_table_mut().ok_or_else(|| TomlError {
                line,
                msg: format!("{} is not a table", sub.join(".")),
            })?;
            let pos = entries.iter().position(|(ek, _)| ek == k).ok_or_else(|| TomlError {
                line,
                msg: format!("missing table {}", sub.join(".")),
            })?;
            let child = &mut entries[pos].1;
            if aot_paths.contains(sub) {
                let arr = match child {
                    TomlVal::Array(a) => a,
                    _ => return Err(TomlError { line, msg: format!("{} is not an array of tables", sub.join(".")) }),
                };
                cur = arr.last_mut().ok_or_else(|| TomlError {
                    line,
                    msg: format!("empty array of tables {}", sub.join(".")),
                })?;
            } else {
                cur = child;
            }
        }
        Ok(cur)
    }

    fn ensure_implicit_table<'v>(
        mut cur: &'v mut TomlVal,
        keys: &[String],
        explicit_tables: &HashSet<Vec<String>>,
        implicit_tables: &mut HashSet<Vec<String>>,
        dotted_tables: &HashSet<Vec<String>>,
        aot_paths: &HashSet<Vec<String>>,
        closed_tables: &HashSet<Vec<String>>,
        line: usize,
    ) -> Result<(&'v mut TomlVal, Vec<String>), TomlError> {
        let mut path = Vec::new();
        for (idx, k) in keys.iter().enumerate() {
            path.push(k.clone());
            if closed_tables.contains(&path) {
                return Err(TomlError { line, msg: format!("cannot modify inline table {}", path.join(".")) });
            }
            let is_last = idx + 1 == keys.len();
            let entries = cur.as_table_mut().ok_or_else(|| TomlError {
                line,
                msg: format!("{} is not a table", path.join(".")),
            })?;
            let pos_opt = entries.iter().position(|(ek, _)| ek == k);
            match pos_opt {
                Some(idx_e) => {
                    if aot_paths.contains(&path) {
                        if is_last {
                            return Ok((&mut entries[idx_e].1, path));
                        }
                        let arr = match &mut entries[idx_e].1 {
                            TomlVal::Array(a) => a,
                            _ => return Err(TomlError { line, msg: format!("{} is not an array", path.join(".")) }),
                        };
                        cur = arr.last_mut().ok_or_else(|| TomlError {
                            line,
                            msg: format!("empty AOT {}", path.join(".")),
                        })?;
                    } else if matches!(entries[idx_e].1, TomlVal::Table(_)) {
                        if !is_last && dotted_tables.contains(&path) {
                            // Dotted table can have sub-headers in TOML? Actually in TOML:
                            // `a.b = 1` then `[a.c]` is allowed; `[a]` is disallowed!
                            // Our check on `[a]` handles explicit_tables vs dotted_tables.
                        }
                        cur = &mut entries[idx_e].1;
                    } else {
                        return Err(TomlError {
                            line,
                            msg: format!("key '{}' is already defined as non-table", path.join(".")),
                        });
                    }
                }
                None => {
                    if !is_last {
                        implicit_tables.insert(path.clone());
                    }
                    let _ = explicit_tables;
                    entries.push((k.clone(), TomlVal::Table(Vec::new())));
                    let idx_new = entries.len() - 1;
                    cur = &mut entries[idx_new].1;
                }
            }
        }
        Ok((cur, path))
    }

    fn insert_table_header(&mut self, root: &mut TomlVal, keys: &[String]) -> Result<(), TomlError> {
        let prefix = &keys[..keys.len() - 1];
        let last = keys.last().unwrap();
        let (parent, _) = Self::ensure_implicit_table(
            root,
            prefix,
            &self.explicit_tables,
            &mut self.implicit_tables,
            &self.dotted_tables,
            &self.aot_paths,
            &self.closed_tables,
            self.line,
        )?;
        let full = keys.to_vec();
        if self.explicit_tables.contains(&full) || self.dotted_tables.contains(&full) {
            return self.err(format!("duplicate table [{}]", keys.join(".")));
        }
        if self.aot_paths.contains(&full) {
            return self.err(format!("cannot redefine array of tables '{}' as table", keys.join(".")));
        }
        let entries = parent.as_table_mut().ok_or_else(|| TomlError {
            line: self.line,
            msg: format!("parent of [{}] is not a table", keys.join(".")),
        })?;
        if let Some((_, existing)) = entries.iter().find(|(ek, _)| ek == last) {
            if !matches!(existing, TomlVal::Table(_)) || !self.implicit_tables.contains(&full) {
                return self.err(format!("cannot redefine key '{}' as table", keys.join(".")));
            }
        } else {
            entries.push((last.clone(), TomlVal::Table(Vec::new())));
        }
        self.explicit_tables.insert(full);
        Ok(())
    }

    fn insert_aot(&mut self, root: &mut TomlVal, keys: &[String]) -> Result<(), TomlError> {
        let prefix = &keys[..keys.len() - 1];
        let last = keys.last().unwrap();
        let (parent, _) = Self::ensure_implicit_table(
            root,
            prefix,
            &self.explicit_tables,
            &mut self.implicit_tables,
            &self.dotted_tables,
            &self.aot_paths,
            &self.closed_tables,
            self.line,
        )?;
        let full = keys.to_vec();
        if self.explicit_tables.contains(&full) || self.implicit_tables.contains(&full) || self.dotted_tables.contains(&full) {
            return self.err(format!("cannot define [[{}]] over existing table", keys.join(".")));
        }
        let entries = parent.as_table_mut().ok_or_else(|| TomlError {
            line: self.line,
            msg: format!("parent of [[{}]] is not a table", keys.join(".")),
        })?;
        if let Some((_, existing)) = entries.iter_mut().find(|(ek, _)| ek == last) {
            let arr = match existing {
                TomlVal::Array(a) => a,
                _ => return Err(TomlError { line: self.line, msg: format!("'{}' is not an array of tables", keys.join(".")) }),
            };
            arr.push(TomlVal::Table(Vec::new()));
        } else {
            entries.push((last.clone(), TomlVal::Array(vec![TomlVal::Table(Vec::new())])));
            self.aot_paths.insert(full);
        }
        Ok(())
    }

    fn insert_key_val(
        &mut self,
        root: &mut TomlVal,
        cur_table: &[String],
        rel_keys: &[String],
        val: TomlVal,
    ) -> Result<(), TomlError> {
        let mut target = if cur_table.is_empty() {
            root
        } else {
            Self::navigate_last_aot_aware(root, cur_table, &self.aot_paths, self.line)?
        };
        let mut full_path = cur_table.to_vec();
        let mut i = 0usize;
        while i + 1 < rel_keys.len() {
            let k = &rel_keys[i];
            full_path.push(k.clone());
            if self.explicit_tables.contains(&full_path) || self.closed_tables.contains(&full_path) {
                return self.err(format!("cannot add dotted key inside existing table {}", full_path.join(".")));
            }
            let entries = target.as_table_mut().ok_or_else(|| TomlError {
                line: self.line,
                msg: format!("{} is not a table", full_path.join(".")),
            })?;
            let pos = match entries.iter().position(|(ek, _)| ek == k) {
                Some(idx) => {
                    if !matches!(entries[idx].1, TomlVal::Table(_)) || self.implicit_tables.contains(&full_path) {
                        return self.err(format!("cannot overwrite key {}", full_path.join(".")));
                    }
                    idx
                }
                None => {
                    self.dotted_tables.insert(full_path.clone());
                    entries.push((k.clone(), TomlVal::Table(Vec::new())));
                    entries.len() - 1
                }
            };
            target = &mut entries[pos].1;
            i += 1;
        }
        let leaf = rel_keys.last().unwrap();
        full_path.push(leaf.clone());
        let entries = target.as_table_mut().ok_or_else(|| TomlError {
            line: self.line,
            msg: format!("parent of {} is not a table", full_path.join(".")),
        })?;
        if entries.iter().any(|(ek, _)| ek == leaf) {
            return self.err(format!("duplicate key '{}'", full_path.join(".")));
        }
        if matches!(val, TomlVal::Table(_)) {
            self.closed_tables.insert(full_path);
        }
        entries.push((leaf.clone(), val));
        Ok(())
    }

    fn insert_dotted_into(
        entries: &mut Vec<(String, TomlVal)>,
        rel_keys: &[String],
        val: TomlVal,
        local_keys: &mut HashSet<Vec<String>>,
        local_tables: &mut HashSet<Vec<String>>,
        line: usize,
    ) -> Result<(), TomlError> {
        let mut cur_entries = entries;
        let mut path = Vec::new();
        for (i, k) in rel_keys.iter().enumerate() {
            path.push(k.clone());
            if i + 1 == rel_keys.len() {
                if cur_entries.iter().any(|(ek, _)| ek == k) {
                    return Err(TomlError { line, msg: format!("duplicate key in inline table: {k}") });
                }
                local_keys.insert(path);
                cur_entries.push((k.clone(), val));
                return Ok(());
            } else {
                let pos = match cur_entries.iter().position(|(ek, _)| ek == k) {
                    Some(idx) => {
                        if !local_tables.contains(&path) {
                            return Err(TomlError { line, msg: format!("cannot reopen key {k} in inline table") });
                        }
                        idx
                    }
                    None => {
                        local_tables.insert(path.clone());
                        cur_entries.push((k.clone(), TomlVal::Table(Vec::new())));
                        cur_entries.len() - 1
                    }
                };
                cur_entries = cur_entries[pos]
                    .1
                    .as_table_mut()
                    .ok_or_else(|| TomlError { line, msg: "expected table in inline table".to_string() })?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_all_embedded_and_example_tomls() {
        let srcs = [
            include_str!("../../../../xiryu-forge/declarative_templates/cluster.toml"),
            include_str!("../../../../xiryu-forge/declarative_templates/config_policy.toml"),
            include_str!("../../../../xiryu-forge/declarative_templates/db_migration.toml"),
            include_str!("../../../../xiryu-forge/declarative_templates/protocol.toml"),
            include_str!("../../../../xiryu-forge/declarative_templates/state_machine.toml"),
            include_str!("../../../../xiryu-forge/declarative_templates/workflow.toml"),
            include_str!("../../../../examples/declarative/approval_declarative.toml"),
            include_str!("../../../../examples/declarative/order_flow.toml"),
            include_str!("../../../../examples/declarative/peterson_dsl.toml"),
        ];
        for (idx, src) in srcs.iter().enumerate() {
            let doc = parse_toml(src).unwrap_or_else(|e| panic!("failed to parse TOML #{idx}: {e}"));
            assert!(doc.get("domain").is_some(), "TOML #{idx} missing [domain]");
        }
    }

    #[test]
    fn toml_edge_cases_and_errors() {
        let v = parse_toml(
            r#"
# comment
[a.b]
s1 = """
hello ""world"" \
   indented
end"""
s2 = 'raw \n\t'
n = 50_000
arr = [
  { k = "x", b = true },
  { k = "y", b = false }, # trailing comment
]
"#,
        )
        .unwrap();
        let b = v.get("a").unwrap().get("b").unwrap();
        assert_eq!(b.get("s1").unwrap().as_str(), Some("hello \"\"world\"\" indented\nend"));
        assert_eq!(b.get("s2").unwrap().as_str(), Some(r"raw \n\t"));
        assert_eq!(b.get("n").unwrap().as_int(), Some(50_000));
        assert_eq!(b.get("arr").unwrap().as_array().unwrap().len(), 2);

        assert!(parse_toml("[a]\nx = 1\nx = 2\n").is_err());
        assert!(parse_toml("[a]\n[a]\n").is_err());
    }
}
