//! Hand-written SQL lexer, pragma parser, statement splitter, and cursor helpers.

use super::{
    is_sqlm_ident, match_deploy_pragma, parse_rolling_deploy_opts_str, py_repr, sql_err,
    validate_sqlm_ident, SqlExtractError,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TokenKind {
    Word,
    QIdent,
    StringLit,
    DollarString,
    Number,
    Punct,
    Op,
    PragmaStmt,
    PragmaSoftDelete,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Token {
    pub kind: TokenKind,
    pub value: String,
    pub raw: String,
    pub line: usize,
    pub col: usize,
}

impl Token {
    pub fn upper(&self) -> String {
        if self.kind == TokenKind::Word {
            self.value.to_ascii_uppercase()
        } else {
            String::new()
        }
    }

    pub fn is_word(&self, word_upper: &str) -> bool {
        self.kind == TokenKind::Word && self.value.eq_ignore_ascii_case(word_upper)
    }

    pub fn is_word_in(&self, words_upper: &[&str]) -> bool {
        self.kind == TokenKind::Word
            && words_upper
                .iter()
                .any(|w| self.value.eq_ignore_ascii_case(w))
    }

    pub fn is_punct(&self, ch: &str) -> bool {
        self.kind == TokenKind::Punct && self.value == ch
    }

    pub fn is_op(&self, op: &str) -> bool {
        self.kind == TokenKind::Op && self.value == op
    }
}

#[derive(Debug, Clone)]
pub struct SqlStatement {
    pub tokens: Vec<Token>,
    pub filename: String,
    pub line: usize,
    pub snippet: String,
}

#[derive(Debug, Clone)]
pub struct PragmaDirective {
    pub directive: String,
    pub filename: String,
    pub line: usize,
    pub raw: String,
}

#[derive(Debug, Clone)]
pub enum StmtOrPragma {
    Stmt(SqlStatement),
    Pragma(PragmaDirective),
}

fn is_ascii_sql_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\r' | b'\x0c' | b'\x0b')
}

fn is_ascii_sql_ws_or_nl(b: u8) -> bool {
    is_ascii_sql_ws(b) || b == b'\n'
}

fn slice_chars(s: &str, char_start: usize, char_end: usize) -> &str {
    let start_b = s
        .char_indices()
        .nth(char_start)
        .map_or(s.len(), |(idx, _)| idx);
    let end_b = s
        .char_indices()
        .nth(char_end)
        .map_or(s.len(), |(idx, _)| idx);
    &s[start_b..end_b]
}

fn char_pos_from_byte(s: &str, byte_idx: usize) -> usize {
    s[..byte_idx].chars().count()
}

fn match_xiryu_pragma(body: &str) -> Option<&str> {
    if body.len() < 5 {
        return None;
    }
    let head = body.get(..5)?;
    if !head.eq_ignore_ascii_case("xiryu") {
        return None;
    }
    let mut rest = &body[5..];
    rest = rest.trim_start();
    rest.strip_prefix(':')
}

fn match_soft_delete_pragma(s: &str) -> Option<String> {
    let after = s.strip_prefix("soft_delete")?;
    if after.is_empty() {
        return Some(String::new());
    }
    let first = after.chars().next()?;
    if !first.is_whitespace() {
        return None;
    }
    let arg = after.trim_start();
    let mut chars = arg.chars();
    let c0 = chars.next()?;
    if !(c0.is_ascii_alphabetic() || c0 == '_') {
        return None;
    }
    if chars.all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '.') {
        Some(arg.to_string())
    } else {
        None
    }
}

fn match_dollar_delim(rest: &str) -> Option<&str> {
    let b = rest.as_bytes();
    if !b.starts_with(b"$") {
        return None;
    }
    if b.get(1) == Some(&b'$') {
        return Some("$$");
    }
    let mut idx = 1usize;
    let c0 = *b.get(idx)?;
    if !(c0.is_ascii_alphabetic() || c0 == b'_') {
        return None;
    }
    idx += 1;
    while idx < b.len() {
        let c = b[idx];
        if c == b'$' {
            return std::str::from_utf8(&b[..=idx]).ok();
        }
        if c.is_ascii_alphanumeric() || c == b'_' {
            idx += 1;
        } else {
            return None;
        }
    }
    None
}

fn scan_number(rest: &str) -> &str {
    let b = rest.as_bytes();
    let mut idx = 0usize;
    while idx < b.len() && b[idx].is_ascii_digit() {
        idx += 1;
    }
    if b.get(idx) == Some(&b'.') && b.get(idx + 1).is_some_and(|c| c.is_ascii_digit()) {
        idx += 1;
        while idx < b.len() && b[idx].is_ascii_digit() {
            idx += 1;
        }
    }
    if matches!(b.get(idx), Some(b'e' | b'E')) {
        let mut exp_i = idx + 1;
        if matches!(b.get(exp_i), Some(b'+' | b'-')) {
            exp_i += 1;
        }
        if b.get(exp_i).is_some_and(|c| c.is_ascii_digit()) {
            idx = exp_i + 1;
            while idx < b.len() && b[idx].is_ascii_digit() {
                idx += 1;
            }
        }
    }
    &rest[..idx]
}

pub fn tokenize_sql(text: &str, filename: &str, dialect: &str) -> Result<Vec<Token>, SqlExtractError> {
    if let Some(nul_b) = text.find('\x00') {
        let nul_c = char_pos_from_byte(text, nul_b);
        let nul_line = text[..nul_b].bytes().filter(|&b| b == b'\n').count() + 1;
        let total_c = text.chars().count();
        let start_c = nul_c.saturating_sub(16);
        let end_c = (nul_c + 32).min(total_c);
        let snip = py_repr(slice_chars(text, start_c, end_c));
        return Err(sql_err(
            filename,
            Some(nul_line),
            "NUL byte (\\x00) is not allowed in migration SQL",
            Some(&snip),
        ));
    }

    let text = text.replace("\r\n", "\n");
    if let Some(cr_b) = text.find('\r') {
        let cr_c = char_pos_from_byte(&text, cr_b);
        let line_no = text[..cr_b].bytes().filter(|&b| b == b'\n').count() + 1;
        let total_c = text.chars().count();
        let start_c = cr_c.saturating_sub(16);
        let end_c = (cr_c + 48).min(total_c);
        let snip = slice_chars(&text, start_c, end_c).replace('\r', "\\r");
        return Err(sql_err(
            filename,
            Some(line_no),
            "bare carriage return (\\r without \\n) is not supported in migration SQL; normalize line endings to LF or CRLF",
            Some(&snip),
        ));
    }

    let mut tokens = Vec::new();
    let bytes = text.as_bytes();
    let n = bytes.len();
    let mut i = 0usize;
    let mut line = 1usize;
    let mut line_start_b = 0usize;

    let cur_col = |pos_b: usize, ls_b: usize| -> usize { text[ls_b..pos_b].chars().count() + 1 };

    while i < n {
        let b = bytes[i];
        if is_ascii_sql_ws(b) {
            i += 1;
            continue;
        }
        if b == b'\n' {
            i += 1;
            line += 1;
            line_start_b = i;
            continue;
        }

        let start_line = line;
        let start_col = cur_col(i, line_start_b);
        let ch = text[i..].chars().next().unwrap();
        let ch_len = ch.len_utf8();

        // Line comment `-- ...` (MySQL requires whitespace or EOF immediately after `--`)
        if b == b'-'
            && i + 1 < n
            && bytes[i + 1] == b'-'
            && (dialect != "mysql" || i + 2 == n || is_ascii_sql_ws_or_nl(bytes[i + 2]))
        {
            let end = text[i + 2..]
                .find('\n')
                .map_or(n, |rel| i + 2 + rel);
            let raw_comment = &text[i..end];
            let body = text[i + 2..end].trim();
            if let Some(prag) = match_xiryu_pragma(body) {
                let directive = prag.trim();
                if directive == "migration_start" {
                    tokens.push(Token {
                        kind: TokenKind::PragmaStmt,
                        value: "migration_start".to_string(),
                        raw: raw_comment.to_string(),
                        line: start_line,
                        col: start_col,
                    });
                } else if let Some((dep_kind, r1, r2, opts_raw)) = match_deploy_pragma(directive) {
                    validate_sqlm_ident(&r1, "release", filename, Some(start_line), Some(raw_comment))?;
                    validate_sqlm_ident(&r2, "release", filename, Some(start_line), Some(raw_comment))?;
                    if r1.eq_ignore_ascii_case(&r2) {
                        return Err(sql_err(
                            filename,
                            Some(start_line),
                            &format!(
                                "`{dep_kind}` source and target release must be distinct ({})",
                                py_repr(&r1)
                            ),
                            Some(raw_comment),
                        ));
                    }
                    let opts_suf = parse_rolling_deploy_opts_str(
                        opts_raw.as_deref(),
                        dep_kind,
                        filename,
                        Some(start_line),
                        Some(raw_comment),
                    )?;
                    tokens.push(Token {
                        kind: TokenKind::PragmaStmt,
                        value: format!("{dep_kind} {r1} -> {r2}{opts_suf}"),
                        raw: raw_comment.to_string(),
                        line: start_line,
                        col: start_col,
                    });
                } else if let Some(target) = match_soft_delete_pragma(directive) {
                    tokens.push(Token {
                        kind: TokenKind::PragmaSoftDelete,
                        value: target,
                        raw: raw_comment.to_string(),
                        line: start_line,
                        col: start_col,
                    });
                } else {
                    return Err(sql_err(
                        filename,
                        Some(start_line),
                        &format!("unrecognized -- xiryu: directive {}", py_repr(directive)),
                        Some(raw_comment),
                    ));
                }
            }
            i = end;
            continue;
        }

        // Block comment `/* ... */`
        if b == b'/' && i + 1 < n && bytes[i + 1] == b'*' {
            let is_exec = (i + 2 < n && bytes[i + 2] == b'!')
                || (dialect == "mysql"
                    && i + 3 < n
                    && bytes[i + 2].eq_ignore_ascii_case(&b'm')
                    && bytes[i + 3] == b'!');
            if is_exec {
                let end_preview = text[i + 2..].find("*/").map(|rel| i + 2 + rel);
                let snip = match end_preview {
                    Some(ep) => &text[i..ep + 2],
                    None => {
                        let start_c = char_pos_from_byte(&text, i);
                        let end_c = (start_c + 64).min(text.chars().count());
                        slice_chars(&text, start_c, end_c)
                    }
                };
                return Err(sql_err(
                    filename,
                    Some(start_line),
                    "executable MySQL/MariaDB conditional comment /*!...*/ / /*M!...*/ is not supported",
                    Some(snip),
                ));
            }
            let mut j = i + 2;
            let mut depth = 1usize;
            let mut closed = false;
            while j < n {
                if bytes[j] == b'\n' {
                    line += 1;
                    line_start_b = j + 1;
                    j += 1;
                } else if dialect == "postgres"
                    && bytes[j] == b'/'
                    && j + 1 < n
                    && bytes[j + 1] == b'*'
                {
                    depth += 1;
                    j += 2;
                } else if bytes[j] == b'*' && j + 1 < n && bytes[j + 1] == b'/' {
                    depth -= 1;
                    j += 2;
                    if depth == 0 {
                        closed = true;
                        break;
                    }
                } else {
                    let clen = text[j..].chars().next().unwrap().len_utf8();
                    j += clen;
                }
            }
            if !closed {
                let sc = char_pos_from_byte(&text, i);
                let ec = (sc + 48).min(text.chars().count());
                return Err(sql_err(
                    filename,
                    Some(start_line),
                    "unterminated /* ... */ block comment",
                    Some(slice_chars(&text, sc, ec)),
                ));
            }
            i = j;
            continue;
        }

        // Postgres C-escaped string literal E'...' / e'...'
        if dialect == "postgres" && (b == b'e' || b == b'E') && i + 1 < n && bytes[i + 1] == b'\'' {
            let mut j = i + 2;
            let mut buf = String::new();
            let mut closed = false;
            while j < n {
                let c = text[j..].chars().next().unwrap();
                if c == '\n' {
                    line += 1;
                    line_start_b = j + 1;
                    buf.push(c);
                    j += 1;
                } else if c == '\\' {
                    if j + 1 >= n {
                        break;
                    }
                    let nxt = text[j + 1..].chars().next().unwrap();
                    if nxt == '\n' {
                        line += 1;
                        line_start_b = j + 2;
                    }
                    buf.push(nxt);
                    j += 1 + nxt.len_utf8();
                } else if c == '\'' {
                    if j + 1 < n && bytes[j + 1] == b'\'' {
                        buf.push('\'');
                        j += 2;
                    } else {
                        j += 1;
                        closed = true;
                        break;
                    }
                } else {
                    buf.push(c);
                    j += c.len_utf8();
                }
            }
            if !closed {
                let sc = char_pos_from_byte(&text, i);
                let ec = (sc + 48).min(text.chars().count());
                return Err(sql_err(
                    filename,
                    Some(start_line),
                    "unterminated string literal",
                    Some(slice_chars(&text, sc, ec)),
                ));
            }
            tokens.push(Token {
                kind: TokenKind::StringLit,
                value: buf,
                raw: text[i..j].to_string(),
                line: start_line,
                col: start_col,
            });
            i = j;
            continue;
        }

        // Single-quoted string literal '...'
        if b == b'\'' {
            let mut j = i + 1;
            let mut buf = String::new();
            let mut closed = false;
            while j < n {
                let c = text[j..].chars().next().unwrap();
                if c == '\n' {
                    line += 1;
                    line_start_b = j + 1;
                    buf.push(c);
                    j += 1;
                } else if dialect == "mysql" && c == '\\' {
                    let sc = char_pos_from_byte(&text, i);
                    let ec = (sc + 48).min(text.chars().count());
                    return Err(sql_err(
                        filename,
                        Some(start_line),
                        "backslash inside '...' string literal in MySQL depends on NO_BACKSLASH_ESCAPES sql_mode; avoid backslashes in SQL string literals",
                        Some(slice_chars(&text, sc, ec)),
                    ));
                } else if c == '\'' {
                    if j + 1 < n && bytes[j + 1] == b'\'' {
                        buf.push('\'');
                        j += 2;
                    } else {
                        j += 1;
                        closed = true;
                        break;
                    }
                } else {
                    buf.push(c);
                    j += c.len_utf8();
                }
            }
            if !closed {
                let sc = char_pos_from_byte(&text, i);
                let ec = (sc + 48).min(text.chars().count());
                return Err(sql_err(
                    filename,
                    Some(start_line),
                    "unterminated single-quoted string literal",
                    Some(slice_chars(&text, sc, ec)),
                ));
            }
            tokens.push(Token {
                kind: TokenKind::StringLit,
                value: buf,
                raw: text[i..j].to_string(),
                line: start_line,
                col: start_col,
            });
            i = j;
            continue;
        }

        // Quoted identifier "..." or `...`
        if b == b'"' || b == b'`' {
            if dialect == "mysql" && b == b'"' {
                let sc = char_pos_from_byte(&text, i);
                let ec = (sc + 48).min(text.chars().count());
                return Err(sql_err(
                    filename,
                    Some(start_line),
                    "double-quoted token \"...\" in MySQL depends on ANSI_QUOTES sql_mode; use '...' for strings or `...` for identifiers",
                    Some(slice_chars(&text, sc, ec)),
                ));
            }
            let quote = ch;
            let qb = b;
            let mut j = i + 1;
            let mut buf = String::new();
            let mut closed = false;
            while j < n {
                let c = text[j..].chars().next().unwrap();
                if c == '\n' {
                    line += 1;
                    line_start_b = j + 1;
                    buf.push(c);
                    j += 1;
                } else if c == quote {
                    if j + 1 < n && bytes[j + 1] == qb {
                        buf.push(quote);
                        j += 2;
                    } else {
                        j += 1;
                        closed = true;
                        break;
                    }
                } else {
                    buf.push(c);
                    j += c.len_utf8();
                }
            }
            if !closed {
                let sc = char_pos_from_byte(&text, i);
                let ec = (sc + 48).min(text.chars().count());
                return Err(sql_err(
                    filename,
                    Some(start_line),
                    &format!("unterminated {quote}...{quote} quoted identifier"),
                    Some(slice_chars(&text, sc, ec)),
                ));
            }
            if buf.is_empty() {
                return Err(sql_err(
                    filename,
                    Some(start_line),
                    "empty quoted identifier",
                    Some(&text[i..j]),
                ));
            }
            tokens.push(Token {
                kind: TokenKind::QIdent,
                value: buf,
                raw: text[i..j].to_string(),
                line: start_line,
                col: start_col,
            });
            i = j;
            continue;
        }

        // Dollar-quoted string $$...$$ or $tag$...$tag$ (PostgreSQL only)
        if b == b'$' && dialect == "postgres" {
            if let Some(delim) = match_dollar_delim(&text[i..]) {
                let j = i + delim.len();
                let Some(rel_end) = text[j..].find(delim) else {
                    let sc = char_pos_from_byte(&text, i);
                    let ec = (sc + 48).min(text.chars().count());
                    return Err(sql_err(
                        filename,
                        Some(start_line),
                        &format!("unterminated dollar-quoted string {delim}"),
                        Some(slice_chars(&text, sc, ec)),
                    ));
                };
                let end_idx = j + rel_end;
                let chunk = &text[j..end_idx];
                let nl_count = chunk.bytes().filter(|&x| x == b'\n').count();
                if nl_count > 0 {
                    line += nl_count;
                    if let Some(last_nl_rel) = chunk.rfind('\n') {
                        line_start_b = j + last_nl_rel + 1;
                    }
                }
                let after = end_idx + delim.len();
                tokens.push(Token {
                    kind: TokenKind::DollarString,
                    value: chunk.to_string(),
                    raw: text[i..after].to_string(),
                    line: start_line,
                    col: start_col,
                });
                i = after;
                continue;
            }
            let sc = char_pos_from_byte(&text, i);
            let ec = (sc + 32).min(text.chars().count());
            return Err(sql_err(
                filename,
                Some(start_line),
                &format!("unexpected character {}", py_repr(&ch.to_string())),
                Some(slice_chars(&text, sc, ec)),
            ));
        }

        // Numbers (ASCII digits; match Python re `^[0-9]+...`)
        if b.is_ascii_digit() {
            let raw_num = scan_number(&text[i..]);
            tokens.push(Token {
                kind: TokenKind::Number,
                value: raw_num.to_string(),
                raw: raw_num.to_string(),
                line: start_line,
                col: start_col,
            });
            i += raw_num.len();
            continue;
        }

        // Unquoted word / identifier: Python `str.isalpha()` / `str.isalnum()` (Issue #127).
        if crate::py_text::py_isalpha(ch) || ch == '_' {
            let mut j = i + ch_len;
            while j < n {
                let nc = text[j..].chars().next().unwrap();
                if crate::py_text::py_isalnum(nc) || nc == '_' || nc == '$' {
                    j += nc.len_utf8();
                } else {
                    break;
                }
            }
            let word = &text[i..j];
            tokens.push(Token {
                kind: TokenKind::Word,
                value: word.to_string(),
                raw: word.to_string(),
                line: start_line,
                col: start_col,
            });
            i = j;
            continue;
        }

        // Punctuation
        if matches!(b, b'(' | b')' | b',' | b';' | b'.' | b'[' | b']') {
            let p = &text[i..i + 1];
            tokens.push(Token {
                kind: TokenKind::Punct,
                value: p.to_string(),
                raw: p.to_string(),
                line: start_line,
                col: start_col,
            });
            i += 1;
            continue;
        }

        // Operators
        if text[i..].starts_with("->>") {
            tokens.push(Token {
                kind: TokenKind::Op,
                value: "->>".to_string(),
                raw: "->>".to_string(),
                line: start_line,
                col: start_col,
            });
            i += 3;
            continue;
        }
        if i + 2 <= n
            && matches!(
                &bytes[i..i + 2],
                b"::" | b"!=" | b"<>" | b"<=" | b">=" | b"||" | b"->" | b"@@"
            )
        {
            let two = &text[i..i + 2];
            tokens.push(Token {
                kind: TokenKind::Op,
                value: two.to_string(),
                raw: two.to_string(),
                line: start_line,
                col: start_col,
            });
            i += 2;
            continue;
        }
        if matches!(
            b,
            b'=' | b'<' | b'>' | b'+' | b'-' | b'*' | b'/' | b'%' | b'@' | b'!' | b'~'
        ) {
            let one = &text[i..i + 1];
            tokens.push(Token {
                kind: TokenKind::Op,
                value: one.to_string(),
                raw: one.to_string(),
                line: start_line,
                col: start_col,
            });
            i += 1;
            continue;
        }

        let sc = char_pos_from_byte(&text, i);
        let ec = (sc + 32).min(text.chars().count());
        return Err(sql_err(
            filename,
            Some(start_line),
            &format!("unexpected character {}", py_repr(&ch.to_string())),
            Some(slice_chars(&text, sc, ec)),
        ));
    }

    Ok(tokens)
}

pub fn tokens_snippet(tokens: &[Token]) -> String {
    let mut parts = Vec::new();
    for tok in tokens.iter().take(24) {
        if matches!(tok.kind, TokenKind::PragmaSoftDelete | TokenKind::PragmaStmt) {
            continue;
        }
        parts.push(tok.raw.as_str());
    }
    parts.join(" ")
}

pub fn split_statements(tokens: &[Token], filename: &str) -> Result<Vec<StmtOrPragma>, SqlExtractError> {
    let mut items = Vec::new();
    let mut cur: Vec<Token> = Vec::new();

    let has_code_tokens =
        |toks: &[Token]| toks.iter().any(|t| t.kind != TokenKind::PragmaSoftDelete);

    for tok in tokens {
        if tok.kind == TokenKind::PragmaStmt {
            if has_code_tokens(&cur) {
                return Err(sql_err(
                    filename,
                    Some(tok.line),
                    "xiryu deploy/migration pragma cannot appear inside an unclosed SQL statement",
                    Some(&tok.raw),
                ));
            }
            if !cur.is_empty() {
                return Err(sql_err(
                    filename,
                    Some(cur[0].line),
                    "dangling -- xiryu: soft_delete pragma before deploy/migration directive",
                    Some(&cur[0].raw),
                ));
            }
            items.push(StmtOrPragma::Pragma(PragmaDirective {
                directive: tok.value.clone(),
                filename: filename.to_string(),
                line: tok.line,
                raw: tok.raw.clone(),
            }));
            continue;
        }

        if tok.is_punct(";") {
            if cur.is_empty() {
                continue;
            }
            if !has_code_tokens(&cur) {
                return Err(sql_err(
                    filename,
                    Some(cur[0].line),
                    "dangling -- xiryu: soft_delete pragma before ';'",
                    Some(&cur[0].raw),
                ));
            }
            let code_line = cur
                .iter()
                .find(|t| t.kind != TokenKind::PragmaSoftDelete)
                .unwrap()
                .line;
            let snip = tokens_snippet(&cur);
            items.push(StmtOrPragma::Stmt(SqlStatement {
                tokens: std::mem::take(&mut cur),
                filename: filename.to_string(),
                line: code_line,
                snippet: snip,
            }));
            continue;
        }

        cur.push(tok.clone());
    }

    if !cur.is_empty() {
        if !has_code_tokens(&cur) {
            return Err(sql_err(
                filename,
                Some(cur[0].line),
                "dangling -- xiryu: soft_delete pragma at end of file",
                Some(&cur[0].raw),
            ));
        }
        let code_line = cur
            .iter()
            .find(|t| t.kind != TokenKind::PragmaSoftDelete)
            .unwrap()
            .line;
        let snip = tokens_snippet(&cur);
        items.push(StmtOrPragma::Stmt(SqlStatement {
            tokens: cur,
            filename: filename.to_string(),
            line: code_line,
            snippet: snip,
        }));
    }

    Ok(items)
}

pub struct Cursor {
    pub raw_tokens: Vec<Token>,
    pub tokens: Vec<Token>,
    raw_indices: Vec<usize>,
    pub filename: String,
    pub stmt_line: usize,
    pub snippet: String,
    pub pos: usize,
}

impl Cursor {
    pub fn new(tokens: &[Token], filename: &str, stmt_line: usize, snippet: &str) -> Self {
        let mut raw_tokens = Vec::with_capacity(tokens.len());
        let mut code_tokens = Vec::with_capacity(tokens.len());
        let mut raw_indices = Vec::with_capacity(tokens.len());
        for (idx, t) in tokens.iter().enumerate() {
            raw_tokens.push(t.clone());
            if t.kind != TokenKind::PragmaSoftDelete {
                code_tokens.push(t.clone());
                raw_indices.push(idx);
            }
        }
        Self {
            raw_tokens,
            tokens: code_tokens,
            raw_indices,
            filename: filename.to_string(),
            stmt_line,
            snippet: snippet.to_string(),
            pos: 0,
        }
    }

    pub fn at_end(&self) -> bool {
        self.pos >= self.tokens.len()
    }

    pub fn peek(&self) -> Option<&Token> {
        self.tokens.get(self.pos)
    }

    pub fn peek_offset(&self, offset: usize) -> Option<&Token> {
        self.tokens.get(self.pos + offset)
    }

    pub fn cur_line(&self) -> usize {
        if let Some(tok) = self.peek() {
            tok.line
        } else if let Some(last) = self.tokens.last() {
            last.line
        } else {
            self.stmt_line
        }
    }

    pub fn err(&self, msg: &str, line: Option<usize>) -> SqlExtractError {
        sql_err(
            &self.filename,
            Some(line.unwrap_or_else(|| self.cur_line())),
            msg,
            Some(&self.snippet),
        )
    }

    pub fn advance(&mut self) -> Result<Token, SqlExtractError> {
        let tok = self
            .tokens
            .get(self.pos)
            .cloned()
            .ok_or_else(|| self.err("unexpected end of SQL statement", None))?;
        self.pos += 1;
        Ok(tok)
    }

    pub fn raw_index_of_code_pos(&self, code_pos: usize) -> usize {
        self.raw_indices[code_pos]
    }

    pub fn match_word(&mut self, word_upper: &str) -> Option<Token> {
        let tok = self.peek()?;
        if tok.is_word(word_upper) {
            let t = tok.clone();
            self.pos += 1;
            Some(t)
        } else {
            None
        }
    }

    pub fn match_words(&mut self, words_upper: &[&str]) -> Option<Token> {
        let tok = self.peek()?;
        if tok.is_word_in(words_upper) {
            let t = tok.clone();
            self.pos += 1;
            Some(t)
        } else {
            None
        }
    }

    pub fn expect_word(&mut self, word_upper: &str) -> Result<Token, SqlExtractError> {
        match self.peek() {
            Some(tok) if tok.is_word(word_upper) => {
                let t = tok.clone();
                self.pos += 1;
                Ok(t)
            }
            other => {
                let got = other.map_or("EOF", |t| t.raw.as_str());
                Err(self.err(
                    &format!("expected keyword {word_upper}, got {}", py_repr(got)),
                    None,
                ))
            }
        }
    }

    pub fn match_punct(&mut self, ch: &str) -> Option<Token> {
        let tok = self.peek()?;
        if tok.is_punct(ch) {
            let t = tok.clone();
            self.pos += 1;
            Some(t)
        } else {
            None
        }
    }

    pub fn expect_punct(&mut self, ch: &str) -> Result<Token, SqlExtractError> {
        match self.peek() {
            Some(tok) if tok.is_punct(ch) => {
                let t = tok.clone();
                self.pos += 1;
                Ok(t)
            }
            other => {
                let got = other.map_or("EOF", |t| t.raw.as_str());
                Err(self.err(
                    &format!("expected {}, got {}", py_repr(ch), py_repr(got)),
                    None,
                ))
            }
        }
    }

    pub fn match_op(&mut self, op: &str) -> Option<Token> {
        let tok = self.peek()?;
        if tok.is_op(op) {
            let t = tok.clone();
            self.pos += 1;
            Some(t)
        } else {
            None
        }
    }

    pub fn expect_op(&mut self, op: &str) -> Result<Token, SqlExtractError> {
        match self.peek() {
            Some(tok) if tok.is_op(op) => {
                let t = tok.clone();
                self.pos += 1;
                Ok(t)
            }
            other => {
                let got = other.map_or("EOF", |t| t.raw.as_str());
                Err(self.err(
                    &format!("expected operator {}, got {}", py_repr(op), py_repr(got)),
                    None,
                ))
            }
        }
    }

    pub fn parse_ident(&mut self, kind: &str) -> Result<(String, usize), SqlExtractError> {
        let tok = match self.peek() {
            Some(t) if matches!(t.kind, TokenKind::Word | TokenKind::QIdent) => t.clone(),
            other => {
                let got = other.map_or("EOF", |t| t.raw.as_str());
                return Err(self.err(&format!("expected {kind}, got {}", py_repr(got)), None));
            }
        };
        self.pos += 1;
        let norm = if tok.kind == TokenKind::Word {
            tok.value.to_ascii_lowercase()
        } else {
            tok.value.clone()
        };
        validate_sqlm_ident(
            &norm,
            kind,
            &self.filename,
            Some(tok.line),
            Some(&self.snippet),
        )?;
        Ok((norm, tok.line))
    }

    pub fn parse_raw_ident(&mut self, kind: &str) -> Result<(String, usize), SqlExtractError> {
        let tok = match self.peek() {
            Some(t) if matches!(t.kind, TokenKind::Word | TokenKind::QIdent) => t.clone(),
            other => {
                let got = other.map_or("EOF", |t| t.raw.as_str());
                return Err(self.err(&format!("expected {kind}, got {}", py_repr(got)), None));
            }
        };
        self.pos += 1;
        let norm = if tok.kind == TokenKind::Word {
            tok.value.to_ascii_lowercase()
        } else {
            tok.value.clone()
        };
        if !is_sqlm_ident(&norm) {
            return Err(sql_err(
                &self.filename,
                Some(tok.line),
                &format!(
                    "invalid {kind} {}; must match [A-Za-z_][A-Za-z0-9_]*",
                    py_repr(&norm)
                ),
                Some(&self.snippet),
            ));
        }
        Ok((norm, tok.line))
    }

    pub fn ensure_end(&self) -> Result<(), SqlExtractError> {
        if let Some(tok) = self.peek() {
            return Err(self.err(
                &format!("unexpected trailing token {}", py_repr(&tok.raw)),
                Some(tok.line),
            ));
        }
        Ok(())
    }
}


