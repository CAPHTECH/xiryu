"""Fail-closed SQL migration extractor lowering PostgreSQL & MySQL DDL/DML to `.sqlm` (stdlib only).

Lowers real SQL migration scripts (`migrations/*.sql`, single `.sql` files, or `-` stdin)
plus an optional TOML/JSON releases & baseline-schema manifest into the `sql_migration`
(`.sqlm`) DSFL for zero-downtime concurrent migration verification.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
import tomllib
from typing import Any

import py_text
from runner import XiryuError


class SqlExtractError(XiryuError):
    """SQL migration extraction error (fail-closed -> CLI exit 2)."""


SUPPORTED_DIALECTS: tuple[str, ...] = ("postgres", "mysql")

SUPPORTED_POLICIES: tuple[str, ...] = (
    "read_write_safety",
    "backfill_safety",
    "zero_downtime_lock",
    "fk_integrity",
    "soft_delete_integrity",
)

MAX_HORIZON = 32
MAX_TABLES = 4
MAX_COLS_PER_TABLE = 6
MAX_TOTAL_COLS = 12
MAX_RELEASES = 4
MAX_RAW_MIG_STMTS = 12
MAX_TOTAL_FKS = 6

_SQLM_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Keywords that would create syntactic or enum ambiguity in `.sqlm` / `.xry`
_SQLM_RESERVED_IDENTS: frozenset[str] = frozenset({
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
})

_SERIAL_TYPES: frozenset[str] = frozenset({
    "serial",
    "smallserial",
    "bigserial",
    "serial2",
    "serial4",
    "serial8",
})

_COL_MODIFIER_STOP_WORDS: frozenset[str] = frozenset({
    "NOT",
    "NULL",
    "PRIMARY",
    "UNIQUE",
    "REFERENCES",
    "CHECK",
    "CONSTRAINT",
    "DEFAULT",
    "AUTO_INCREMENT",
    "GENERATED",
    "COLLATE",
    "COMMENT",
    "CHARACTER",
    "CHARSET",
    "ON",
    "ALGORITHM",
    "LOCK",
})

_TYPE_DISALLOWED_STARTERS: frozenset[str] = _COL_MODIFIER_STOP_WORDS | frozenset({
    "KEY",
    "INDEX",
    "FOREIGN",
    "AS",
    "STORED",
    "VIRTUAL",
})

_HARMLESS_SET_VARS: frozenset[str] = frozenset({
    "lock_timeout",
    "statement_timeout",
    "idle_in_transaction_session_timeout",
    "lock_wait_timeout",
    "innodb_lock_wait_timeout",
    "client_min_messages",
    "check_function_bodies",
})

_SQL_LITERAL_NON_COLS: frozenset[str] = frozenset({
    "TRUE",
    "FALSE",
    "CURRENT_TIMESTAMP",
    "CURRENT_DATE",
    "CURRENT_TIME",
    "LOCALTIMESTAMP",
    "LOCALTIME",
    "CURRENT_USER",
    "SESSION_USER",
})

_XIRYU_PRAGMA_RE = re.compile(r"^[xX][iI][rR][yY][uU]\s*:(.*)$")
_DEPLOY_PRAGMA_RE = re.compile(
    r"^(rolling_deploy|start_deploy|complete_deploy)\s+([A-Za-z_][A-Za-z0-9_]*)\s*->\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s*(\(.*\)))?$"
)
_SOFT_DELETE_PRAGMA_RE = re.compile(r"^soft_delete(?:\s+([A-Za-z_][A-Za-z0-9_.]*))?$")


def _parse_rolling_deploy_opts_str(
    opts_raw: str | None,
    *,
    dep_kind: str,
    filename: str,
    line: int | None,
    snippet: str | None = None,
) -> str:
    if not opts_raw:
        return ""
    if dep_kind != "rolling_deploy":
        raise _sql_err(
            filename,
            line,
            f"`{dep_kind}` does not accept deploy parameters {opts_raw!r} (only `rolling_deploy` accepts `(pods: N, min_ready: M)`)",
            snippet,
        )
    inner = opts_raw.strip()
    if not (inner.startswith("(") and inner.endswith(")")):
        raise _sql_err(filename, line, f"invalid rolling_deploy options {opts_raw!r}", snippet)
    body = inner[1:-1].strip()
    if not body:
        return ""
    seen: dict[str, int] = {}
    ordered_parts: list[str] = []
    for part in body.split(","):
        p = part.strip()
        if not p:
            continue
        if ":" not in p:
            raise _sql_err(filename, line, f"expected `<opt>: <int>` in rolling_deploy options, got {p!r}", snippet)
        k_raw, v_raw = (x.strip() for x in p.split(":", 1))
        if k_raw not in ("pods", "min_ready"):
            raise _sql_err(
                filename,
                line,
                f"unknown rolling_deploy parameter {k_raw!r} (expected 'pods' or 'min_ready')",
                snippet,
            )
        if k_raw in seen:
            raise _sql_err(filename, line, f"duplicate rolling_deploy parameter {k_raw!r}", snippet)
        if not re.fullmatch(r"0|[1-9][0-9]*", v_raw):
            raise _sql_err(
                filename,
                line,
                f"invalid integer literal {v_raw!r} for rolling_deploy `{k_raw}`",
                snippet,
            )
        val = int(v_raw)
        if k_raw == "pods" and val < 1:
            raise _sql_err(filename, line, "`pods` must be >= 1 in rolling_deploy", snippet)
        seen[k_raw] = val
        ordered_parts.append(f"{k_raw}: {val}")
    if "pods" in seen and "min_ready" in seen and seen["min_ready"] > seen["pods"]:
        raise _sql_err(filename, line, "`min_ready` cannot exceed `pods` in rolling_deploy", snippet)
    return f" ({', '.join(ordered_parts)})" if ordered_parts else ""


def _one_line_text(text: str, max_len: int = 120) -> str:
    collapsed = re.sub(r"\s+", " ", str(text)).strip()
    if len(collapsed) > max_len:
        return collapsed[: max_len - 3] + "..."
    return collapsed


def _sql_err(
    filename: str,
    line: int | None,
    msg: str,
    snippet: str | None = None,
) -> SqlExtractError:
    clean_msg = _one_line_text(msg, max_len=240)
    loc = f"{filename}:{line}" if line is not None else filename
    if snippet:
        clean_snip = _one_line_text(snippet, max_len=96)
        return SqlExtractError(f"{loc}: {clean_msg} (near: {clean_snip})")
    return SqlExtractError(f"{loc}: {clean_msg}")


def _validate_sqlm_ident(
    raw: str,
    *,
    kind: str,
    filename: str,
    line: int | None = None,
    snippet: str | None = None,
) -> str:
    if not isinstance(raw, str) or not _SQLM_IDENT_RE.match(raw):
        raise _sql_err(
            filename,
            line,
            f"invalid {kind} identifier {raw!r}; must match [A-Za-z_][A-Za-z0-9_]*",
            snippet,
        )
    if raw.lower() in _SQLM_RESERVED_IDENTS:
        raise _sql_err(
            filename,
            line,
            f"{kind} identifier {raw!r} collides with reserved .sqlm keyword",
            snippet,
        )
    return raw


# ---------------------------------------------------------------------------
# Hand-written SQL Tokenizer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Token:
    kind: str  # WORD | QIDENT | STRING | DOLLAR_STRING | NUMBER | PUNCT | OP | PRAGMA_STMT | PRAGMA_SOFT_DELETE
    value: str
    raw: str
    line: int
    col: int

    @property
    def upper(self) -> str:
        return self.value.upper() if self.kind == "WORD" else ""

    def is_word(self, word_upper: str) -> bool:
        return self.kind == "WORD" and self.value.upper() == word_upper

    def is_punct(self, ch: str) -> bool:
        return self.kind == "PUNCT" and self.value == ch

    def is_op(self, op: str) -> bool:
        return self.kind == "OP" and self.value == op


def _tokenize_sql(text: str, filename: str, dialect: str) -> list[Token]:
    nul_idx = text.find("\x00")
    if nul_idx != -1:
        nul_line = text.count("\n", 0, nul_idx) + 1
        raise _sql_err(
            filename,
            nul_line,
            "NUL byte (\\x00) is not allowed in migration SQL",
            repr(text[max(0, nul_idx - 16) : min(len(text), nul_idx + 32)]),
        )
    text = text.replace("\r\n", "\n")
    cr_idx = text.find("\r")
    if cr_idx != -1:
        line_no = text.count("\n", 0, cr_idx) + 1
        snippet = text[max(0, cr_idx - 16) : min(len(text), cr_idx + 48)].replace("\r", "\\r")
        raise _sql_err(
            filename,
            line_no,
            "bare carriage return (\\r without \\n) is not supported in migration SQL; normalize line endings to LF or CRLF",
            snippet,
        )

    tokens: list[Token] = []
    n = len(text)
    i = 0
    line = 1
    line_start = 0

    def cur_col(pos: int) -> int:
        return pos - line_start + 1

    while i < n:
        ch = text[i]

        # Whitespace
        if ch in " \t\r\f\v":
            i += 1
            continue
        if ch == "\n":
            i += 1
            line += 1
            line_start = i
            continue

        start_line = line
        start_col = cur_col(i)

        # Line comment `-- ...` (MySQL requires whitespace or EOF immediately after `--`)
        if (
            ch == "-"
            and i + 1 < n
            and text[i + 1] == "-"
            and (dialect != "mysql" or i + 2 == n or text[i + 2] in " \t\r\n\f\v")
        ):
            end = text.find("\n", i + 2)
            if end == -1:
                end = n
            raw_comment = text[i:end]
            body = text[i + 2 : end].strip()
            m_pragma = _XIRYU_PRAGMA_RE.match(body)
            if m_pragma is not None:
                directive = m_pragma.group(1).strip()
                if directive == "migration_start":
                    tokens.append(Token("PRAGMA_STMT", "migration_start", raw_comment, start_line, start_col))
                else:
                    m_dep = _DEPLOY_PRAGMA_RE.match(directive)
                    if m_dep is not None:
                        dep_kind, r1, r2, opts_raw = m_dep.group(1), m_dep.group(2), m_dep.group(3), m_dep.group(4)
                        _validate_sqlm_ident(r1, kind="release", filename=filename, line=start_line, snippet=raw_comment)
                        _validate_sqlm_ident(r2, kind="release", filename=filename, line=start_line, snippet=raw_comment)
                        if r1.lower() == r2.lower():
                            raise _sql_err(
                                filename,
                                start_line,
                                f"`{dep_kind}` source and target release must be distinct ({r1!r})",
                                raw_comment,
                            )
                        opts_suf = _parse_rolling_deploy_opts_str(
                            opts_raw,
                            dep_kind=dep_kind,
                            filename=filename,
                            line=start_line,
                            snippet=raw_comment,
                        )
                        tokens.append(
                            Token(
                                "PRAGMA_STMT",
                                f"{dep_kind} {r1} -> {r2}{opts_suf}",
                                raw_comment,
                                start_line,
                                start_col,
                            )
                        )
                    else:
                        m_sd = _SOFT_DELETE_PRAGMA_RE.match(directive)
                        if m_sd is not None:
                            target = (m_sd.group(1) or "").strip()
                            tokens.append(
                                Token("PRAGMA_SOFT_DELETE", target, raw_comment, start_line, start_col)
                            )
                        else:
                            raise _sql_err(
                                filename,
                                start_line,
                                f"unrecognized -- xiryu: directive {directive!r}",
                                raw_comment,
                            )
            i = end
            continue

        # Block comment `/* ... */`
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            if i + 2 < n and (
                text[i + 2] == "!"
                or (dialect == "mysql" and i + 3 < n and text[i + 2 : i + 4].upper() == "M!")
            ):
                end_preview = text.find("*/", i + 2)
                snip = text[i : (end_preview + 2 if end_preview != -1 else min(n, i + 64))]
                raise _sql_err(
                    filename,
                    start_line,
                    "executable MySQL/MariaDB conditional comment /*!...*/ / /*M!...*/ is not supported",
                    snip,
                )
            j = i + 2
            depth = 1
            closed = False
            while j < n:
                if text[j] == "\n":
                    line += 1
                    line_start = j + 1
                    j += 1
                elif dialect == "postgres" and text[j] == "/" and j + 1 < n and text[j + 1] == "*":
                    depth += 1
                    j += 2
                elif text[j] == "*" and j + 1 < n and text[j + 1] == "/":
                    depth -= 1
                    j += 2
                    if depth == 0:
                        closed = True
                        break
                else:
                    j += 1
            if not closed:
                raise _sql_err(filename, start_line, "unterminated /* ... */ block comment", text[i : min(n, i + 48)])
            i = j
            continue

        # Postgres C-escaped string literal E'...' / e'...'
        if dialect == "postgres" and ch in ("e", "E") and i + 1 < n and text[i + 1] == "'":
            j = i + 2
            buf: list[str] = []
            closed = False
            while j < n:
                c = text[j]
                if c == "\n":
                    line += 1
                    line_start = j + 1
                    buf.append(c)
                    j += 1
                elif c == "\\":
                    if j + 1 >= n:
                        break
                    nxt = text[j + 1]
                    if nxt == "\n":
                        line += 1
                        line_start = j + 2
                    buf.append(nxt)
                    j += 2
                elif c == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        buf.append("'")
                        j += 2
                    else:
                        j += 1
                        closed = True
                        break
                else:
                    buf.append(c)
                    j += 1
            if not closed:
                raise _sql_err(filename, start_line, "unterminated string literal", text[i : min(n, i + 48)])
            tokens.append(Token("STRING", "".join(buf), text[i:j], start_line, start_col))
            i = j
            continue

        # Single-quoted string literal '...'
        if ch == "'":
            j = i + 1
            buf = []
            closed = False
            while j < n:
                c = text[j]
                if c == "\n":
                    line += 1
                    line_start = j + 1
                    buf.append(c)
                    j += 1
                elif dialect == "mysql" and c == "\\":
                    raise _sql_err(
                        filename,
                        start_line,
                        "backslash inside '...' string literal in MySQL depends on NO_BACKSLASH_ESCAPES sql_mode; avoid backslashes in SQL string literals",
                        text[i : min(n, i + 48)],
                    )
                elif c == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        buf.append("'")
                        j += 2
                    else:
                        j += 1
                        closed = True
                        break
                else:
                    buf.append(c)
                    j += 1
            if not closed:
                raise _sql_err(filename, start_line, "unterminated single-quoted string literal", text[i : min(n, i + 48)])
            tokens.append(Token("STRING", "".join(buf), text[i:j], start_line, start_col))
            i = j
            continue

        # Quoted identifier "..." or `...`
        if ch in ('"', "`"):
            if dialect == "mysql" and ch == '"':
                raise _sql_err(
                    filename,
                    start_line,
                    'double-quoted token "..." in MySQL depends on ANSI_QUOTES sql_mode; use \'...\' for strings or `...` for identifiers',
                    text[i : min(n, i + 48)],
                )
            quote = ch
            j = i + 1
            buf = []
            closed = False
            while j < n:
                c = text[j]
                if c == "\n":
                    line += 1
                    line_start = j + 1
                    buf.append(c)
                    j += 1
                elif c == quote:
                    if j + 1 < n and text[j + 1] == quote:
                        buf.append(quote)
                        j += 2
                    else:
                        j += 1
                        closed = True
                        break
                else:
                    buf.append(c)
                    j += 1
            if not closed:
                raise _sql_err(filename, start_line, f"unterminated {quote}...{quote} quoted identifier", text[i : min(n, i + 48)])
            val = "".join(buf)
            if not val:
                raise _sql_err(filename, start_line, "empty quoted identifier", text[i:j])
            tokens.append(Token("QIDENT", val, text[i:j], start_line, start_col))
            i = j
            continue

        # Dollar-quoted string $$...$$ or $tag$...$tag$ (PostgreSQL only, e.g. DO $$ ... $$)
        if ch == "$" and dialect == "postgres":
            m_tag = re.match(r"^\$([A-Za-z_][A-Za-z0-9_]*)?\$", text[i:])
            if m_tag is not None:
                delim = m_tag.group(0)
                j = i + len(delim)
                end_idx = text.find(delim, j)
                if end_idx == -1:
                    raise _sql_err(
                        filename,
                        start_line,
                        f"unterminated dollar-quoted string {delim}",
                        text[i : min(n, i + 48)],
                    )
                chunk = text[j:end_idx]
                nl_count = chunk.count("\n")
                if nl_count:
                    line += nl_count
                    last_nl = text.rfind("\n", j, end_idx)
                    line_start = last_nl + 1
                after = end_idx + len(delim)
                tokens.append(Token("DOLLAR_STRING", chunk, text[i:after], start_line, start_col))
                i = after
                continue
            raise _sql_err(filename, start_line, f"unexpected character {ch!r}", text[i : min(n, i + 32)])

        # Numbers (ASCII digits: `²` / `٣` are not numbers here; Issue #127)
        if ch.isascii() and ch.isdigit():
            m_num = re.match(r"^[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", text[i:])
            assert m_num is not None
            raw_num = m_num.group(0)
            tokens.append(Token("NUMBER", raw_num, raw_num, start_line, start_col))
            i += len(raw_num)
            continue

        # Unquoted word / identifier (allow `$` continuation so e.g. `f$q$` is one identifier token)
        if py_text.isalpha(ch) or ch == "_":  # pinned Unicode 15.1 (Issue #127), as the native lexer
            j = i + 1
            while j < n and (py_text.isalnum(text[j]) or text[j] in ("_", "$")):
                j += 1
            word = text[i:j]
            tokens.append(Token("WORD", word, word, start_line, start_col))
            i = j
            continue

        # Punctuation
        if ch in "(),;.[]":
            tokens.append(Token("PUNCT", ch, ch, start_line, start_col))
            i += 1
            continue

        # Multi-char operators
        two = text[i : i + 2]
        three = text[i : i + 3]
        if three == "->>":
            tokens.append(Token("OP", three, three, start_line, start_col))
            i += 3
            continue
        if two in ("::", "!=", "<>", "<=", ">=", "||", "->", "@@"):
            tokens.append(Token("OP", two, two, start_line, start_col))
            i += 2
            continue
        if ch in "=<>+-*/%@!~":
            tokens.append(Token("OP", ch, ch, start_line, start_col))
            i += 1
            continue

        raise _sql_err(filename, start_line, f"unexpected character {ch!r}", text[i : min(n, i + 32)])

    return tokens


# ---------------------------------------------------------------------------
# Statement Representation & Splitting
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SqlStatement:
    tokens: list[Token]
    filename: str
    line: int
    snippet: str


@dataclass(frozen=True)
class PragmaDirective:
    directive: str  # "migration_start" | "rolling_deploy r1 -> r2" | ...
    filename: str
    line: int
    raw: str


def _tokens_snippet(tokens: Sequence[Token]) -> str:
    parts: list[str] = []
    for tok in tokens[:24]:
        if tok.kind in ("PRAGMA_SOFT_DELETE", "PRAGMA_STMT"):
            continue
        parts.append(tok.raw)
    return " ".join(parts)


def _split_statements(tokens: Sequence[Token], filename: str) -> list[SqlStatement | PragmaDirective]:
    items: list[SqlStatement | PragmaDirective] = []
    cur: list[Token] = []

    def has_code_tokens(toks: Sequence[Token]) -> bool:
        return any(t.kind != "PRAGMA_SOFT_DELETE" for t in toks)

    for tok in tokens:
        if tok.kind == "PRAGMA_STMT":
            if has_code_tokens(cur):
                raise _sql_err(
                    filename,
                    tok.line,
                    "xiryu deploy/migration pragma cannot appear inside an unclosed SQL statement",
                    tok.raw,
                )
            if cur:
                raise _sql_err(
                    filename,
                    cur[0].line,
                    "dangling -- xiryu: soft_delete pragma before deploy/migration directive",
                    cur[0].raw,
                )
            items.append(PragmaDirective(tok.value, filename, tok.line, tok.raw))
            continue

        if tok.is_punct(";"):
            if not cur:
                continue
            if not has_code_tokens(cur):
                raise _sql_err(
                    filename,
                    cur[0].line,
                    "dangling -- xiryu: soft_delete pragma before ';'",
                    cur[0].raw,
                )
            code_line = next(t.line for t in cur if t.kind != "PRAGMA_SOFT_DELETE")
            items.append(SqlStatement(list(cur), filename, code_line, _tokens_snippet(cur)))
            cur.clear()
            continue

        cur.append(tok)

    if cur:
        if not has_code_tokens(cur):
            raise _sql_err(
                filename,
                cur[0].line,
                "dangling -- xiryu: soft_delete pragma at end of file",
                cur[0].raw,
            )
        code_line = next(t.line for t in cur if t.kind != "PRAGMA_SOFT_DELETE")
        items.append(SqlStatement(list(cur), filename, code_line, _tokens_snippet(cur)))

    return items


# ---------------------------------------------------------------------------
# Schema & Manifest Data Models
# ---------------------------------------------------------------------------


@dataclass
class ColDef:
    name: str
    pk: bool = False
    not_null: bool = False
    has_default: bool = False
    unique: bool = False
    soft_delete: bool = False
    sql_type: str | None = None


@dataclass
class FkDef:
    col: str
    parent_table: str
    parent_col: str
    on_delete: str | None = None  # None | "cascade" | "restrict" | "set_null"


@dataclass
class ConstraintInfo:
    name: str
    kind: str  # "check_nn" | "fk" | "unique" | "pk"
    col: str
    valid: bool = True


@dataclass
class TableState:
    name: str
    baseline_cols: list[ColDef] = field(default_factory=list)
    baseline_fks: list[FkDef] = field(default_factory=list)
    live_cols: dict[str, ColDef] = field(default_factory=dict)  # col_lower -> ColDef
    live_fks: dict[str, FkDef] = field(default_factory=dict)  # col_lower -> FkDef
    live_constraints: dict[str, ConstraintInfo] = field(default_factory=dict)  # cname_lower -> ConstraintInfo
    known_col_names: dict[str, str] = field(default_factory=dict)  # col_lower -> canonical_name


@dataclass
class ReleaseDef:
    name: str
    reads: list[tuple[str, str]] = field(default_factory=list)
    writes: list[tuple[str, str]] = field(default_factory=list)
    soft_deletes: list[str] = field(default_factory=list)
    hard_deletes: list[str] = field(default_factory=list)


@dataclass
class DeployAfterRule:
    after_file: str | None
    after_step: int | None
    from_rel: str
    to_rel: str
    kind: str = "rolling_deploy"
    pods: int | None = None
    min_ready: int | None = None


@dataclass
class ManifestData:
    source_name: str
    dialect: str | None = None
    horizon: int | None = None
    allow_rollback: bool | None = None
    initial_release: str | None = None
    checks: list[str] | None = None
    tables: list[tuple[TableState, list[tuple[str, str, str | None, str | None]]]] = field(default_factory=list)
    releases: list[ReleaseDef] = field(default_factory=list)
    deploy_after: list[DeployAfterRule] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Token Stream Cursor for Statement Parsing
# ---------------------------------------------------------------------------


class _Cursor:
    def __init__(self, tokens: Sequence[Token], filename: str, stmt_line: int, snippet: str) -> None:
        # Filter out PRAGMA_SOFT_DELETE into side map by token index / line
        self.raw_tokens = list(tokens)
        self.tokens: list[Token] = [t for t in tokens if t.kind != "PRAGMA_SOFT_DELETE"]
        self.soft_delete_pragmas: list[Token] = [t for t in tokens if t.kind == "PRAGMA_SOFT_DELETE"]
        self.filename = filename
        self.stmt_line = stmt_line
        self.snippet = snippet
        self.pos = 0

    def at_end(self) -> bool:
        return self.pos >= len(self.tokens)

    def peek(self, offset: int = 0) -> Token | None:
        idx = self.pos + offset
        if 0 <= idx < len(self.tokens):
            return self.tokens[idx]
        return None

    def cur_line(self) -> int:
        tok = self.peek()
        if tok is not None:
            return tok.line
        if self.tokens:
            return self.tokens[-1].line
        return self.stmt_line

    def err(self, msg: str, line: int | None = None) -> SqlExtractError:
        return _sql_err(self.filename, line if line is not None else self.cur_line(), msg, self.snippet)

    def advance(self) -> Token:
        tok = self.peek()
        if tok is None:
            raise self.err("unexpected end of SQL statement")
        self.pos += 1
        return tok

    def match_word(self, *words_upper: str) -> Token | None:
        tok = self.peek()
        if tok is not None and tok.kind == "WORD" and tok.value.upper() in words_upper:
            self.pos += 1
            return tok
        return None

    def expect_word(self, word_upper: str) -> Token:
        tok = self.peek()
        if tok is None or not tok.is_word(word_upper):
            got = tok.raw if tok is not None else "EOF"
            raise self.err(f"expected keyword {word_upper}, got {got!r}")
        self.pos += 1
        return tok

    def match_punct(self, ch: str) -> Token | None:
        tok = self.peek()
        if tok is not None and tok.is_punct(ch):
            self.pos += 1
            return tok
        return None

    def expect_punct(self, ch: str) -> Token:
        tok = self.peek()
        if tok is None or not tok.is_punct(ch):
            got = tok.raw if tok is not None else "EOF"
            raise self.err(f"expected {ch!r}, got {got!r}")
        self.pos += 1
        return tok

    def match_op(self, op: str) -> Token | None:
        tok = self.peek()
        if tok is not None and tok.is_op(op):
            self.pos += 1
            return tok
        return None

    def expect_op(self, op: str) -> Token:
        tok = self.peek()
        if tok is None or not tok.is_op(op):
            got = tok.raw if tok is not None else "EOF"
            raise self.err(f"expected operator {op!r}, got {got!r}")
        self.pos += 1
        return tok

    def parse_ident(self, kind: str = "identifier") -> tuple[str, int]:
        tok = self.peek()
        if tok is None or tok.kind not in ("WORD", "QIDENT"):
            got = tok.raw if tok is not None else "EOF"
            raise self.err(f"expected {kind}, got {got!r}")
        self.pos += 1
        norm = tok.value.lower() if tok.kind == "WORD" else tok.value
        _validate_sqlm_ident(norm, kind=kind, filename=self.filename, line=tok.line, snippet=self.snippet)
        return norm, tok.line

    def parse_raw_ident(self, kind: str = "identifier") -> tuple[str, int]:
        """Parse an identifier (such as index/schema/constraint name) allowing SQL keywords when quoted or non-clause."""
        tok = self.peek()
        if tok is None or tok.kind not in ("WORD", "QIDENT"):
            got = tok.raw if tok is not None else "EOF"
            raise self.err(f"expected {kind}, got {got!r}")
        self.pos += 1
        norm = tok.value.lower() if tok.kind == "WORD" else tok.value
        if not _SQLM_IDENT_RE.match(norm):
            raise _sql_err(
                self.filename,
                tok.line,
                f"invalid {kind} {norm!r}; must match [A-Za-z_][A-Za-z0-9_]*",
                self.snippet,
            )
        return norm, tok.line

    def ensure_end(self) -> None:
        tok = self.peek()
        if tok is not None:
            raise self.err(f"unexpected trailing token {tok.raw!r}", line=tok.line)


def _normalize_on_delete(mode_raw: str, *, filename: str, line: int | None, snippet: str | None = None) -> str:
    m = mode_raw.strip().lower().replace(" ", "_")
    if m == "cascade":
        return "cascade"
    if m in ("restrict", "no_action"):
        return "restrict"
    if m == "set_null":
        return "set_null"
    raise _sql_err(
        filename,
        line,
        f"unsupported ON DELETE action {mode_raw!r} (expected CASCADE, RESTRICT, NO ACTION, or SET NULL)",
        snippet,
    )


# ---------------------------------------------------------------------------
# Manifest Parser (TOML / JSON)
# ---------------------------------------------------------------------------


def _parse_manifest(releases_path: Path) -> ManifestData:
    fname = releases_path.name
    try:
        raw_text = releases_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise SqlExtractError(f"cannot read releases manifest {releases_path}: {e}") from e

    def _reject_dup_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise SqlExtractError(f"{fname}: duplicate JSON key {k!r}")
            out[k] = v
        return out

    suffix = releases_path.suffix.lower()
    try:
        if suffix == ".json":
            doc = json.loads(raw_text, object_pairs_hook=_reject_dup_json_pairs)
        elif suffix == ".toml":
            doc = tomllib.loads(raw_text)
        else:
            stripped = raw_text.lstrip()
            if stripped.startswith("{"):
                doc = json.loads(raw_text, object_pairs_hook=_reject_dup_json_pairs)
            else:
                doc = tomllib.loads(raw_text)
    except (json.JSONDecodeError, tomllib.TOMLDecodeError) as e:
        raise SqlExtractError(f"invalid releases manifest {fname}: {e}") from e

    if not isinstance(doc, Mapping):
        raise SqlExtractError(f"{fname}: top-level manifest must be a table/object")

    allowed_top = {
        "dialect",
        "horizon",
        "allow_rollback",
        "initial_release",
        "checks",
        "tables",
        "releases",
        "deploy_after",
    }
    unknown_top = set(doc.keys()) - allowed_top
    if unknown_top:
        bad = ", ".join(sorted(str(k) for k in unknown_top))
        raise SqlExtractError(f"{fname}: unknown top-level manifest key(s): {bad}")

    manifest = ManifestData(source_name=fname)

    if "dialect" in doc:
        d = doc["dialect"]
        if not isinstance(d, str) or d.lower() not in SUPPORTED_DIALECTS:
            raise SqlExtractError(
                f"{fname}: invalid dialect {d!r}; expected one of {', '.join(SUPPORTED_DIALECTS)}"
            )
        manifest.dialect = d.lower()

    if "horizon" in doc:
        h = doc["horizon"]
        if isinstance(h, bool) or not isinstance(h, int) or h < 0 or h > MAX_HORIZON:
            raise SqlExtractError(f"{fname}: horizon must be an integer in 0..{MAX_HORIZON}, got {h!r}")
        manifest.horizon = h

    if "allow_rollback" in doc:
        ar = doc["allow_rollback"]
        if not isinstance(ar, bool):
            raise SqlExtractError(f"{fname}: allow_rollback must be a boolean, got {ar!r}")
        manifest.allow_rollback = ar

    if "initial_release" in doc:
        ir = doc["initial_release"]
        if not isinstance(ir, str):
            raise SqlExtractError(f"{fname}: initial_release must be a string, got {ir!r}")
        manifest.initial_release = _validate_sqlm_ident(ir, kind="release", filename=fname)

    if "checks" in doc:
        raw_checks = doc["checks"]
        if not isinstance(raw_checks, list) or not raw_checks:
            raise SqlExtractError(f"{fname}: checks must be a non-empty list of policy names")
        manifest.checks = _normalize_checks(raw_checks, source=fname)

    if "tables" in doc:
        raw_tables = doc["tables"]
        if not isinstance(raw_tables, list):
            raise SqlExtractError(f"{fname}: tables must be a list of table objects")
        for idx, tbl_obj in enumerate(raw_tables):
            if not isinstance(tbl_obj, Mapping):
                raise SqlExtractError(f"{fname}: tables[{idx}] must be a table/object")
            allowed_tbl = {"name", "columns", "fks", "constraints"}
            unk_tbl = set(tbl_obj.keys()) - allowed_tbl
            if unk_tbl:
                raise SqlExtractError(f"{fname}: unknown key(s) in tables[{idx}]: {', '.join(sorted(unk_tbl))}")
            tname_raw = tbl_obj.get("name")
            if not isinstance(tname_raw, str):
                raise SqlExtractError(f"{fname}: tables[{idx}].name must be a string")
            tname = _validate_sqlm_ident(tname_raw, kind="table", filename=fname)

            raw_cols = tbl_obj.get("columns")
            if not isinstance(raw_cols, list) or not raw_cols:
                raise SqlExtractError(f"{fname}: table {tname!r} must define a non-empty columns list")

            tstate = TableState(name=tname)
            has_pk = False
            has_soft_del = False
            for c_idx, col_obj in enumerate(raw_cols):
                if not isinstance(col_obj, Mapping):
                    raise SqlExtractError(f"{fname}: table {tname!r} columns[{c_idx}] must be an object")
                allowed_col = {"name", "pk", "not_null", "nullable", "default", "unique", "soft_delete", "type"}
                unk_col = set(col_obj.keys()) - allowed_col
                if unk_col:
                    raise SqlExtractError(
                        f"{fname}: unknown key(s) in table {tname!r} columns[{c_idx}]: {', '.join(sorted(unk_col))}"
                    )
                cname_raw = col_obj.get("name")
                if not isinstance(cname_raw, str):
                    raise SqlExtractError(f"{fname}: table {tname!r} columns[{c_idx}].name must be a string")
                cname = _validate_sqlm_ident(cname_raw, kind="column", filename=fname)
                if cname.lower() in tstate.live_cols:
                    raise SqlExtractError(f"{fname}: duplicate column {cname!r} in table {tname!r}")

                def _bool_opt(key: str, _obj: Mapping[str, Any] = col_obj) -> bool | None:
                    if key not in _obj:
                        return None
                    v = _obj[key]
                    if not isinstance(v, bool):
                        raise SqlExtractError(f"{fname}: table {tname!r} column {cname!r}.{key} must be a boolean")
                    return v

                pk = bool(_bool_opt("pk"))
                nn_opt = _bool_opt("not_null")
                null_opt = _bool_opt("nullable")
                def_opt = bool(_bool_opt("default"))
                uq_opt = bool(_bool_opt("unique"))
                sd_opt = _bool_opt("soft_delete")
                raw_type_opt: str | None = None
                if "type" in col_obj:
                    tv = col_obj["type"]
                    if not isinstance(tv, str) or not tv.strip():
                        raise SqlExtractError(f"{fname}: table {tname!r} column {cname!r}.type must be a non-empty string")
                    raw_type_opt = tv.strip()

                if nn_opt is True and null_opt is True:
                    raise SqlExtractError(
                        f"{fname}: table {tname!r} column {cname!r} cannot be both not_null and nullable"
                    )
                if pk and (nn_opt is False or null_opt is True):
                    raise SqlExtractError(f"{fname}: primary key column {tname}.{cname} cannot be nullable")
                if pk and has_pk:
                    raise SqlExtractError(f"{fname}: composite/multiple primary keys in table {tname!r} are not supported")
                if pk:
                    has_pk = True

                not_null = True if (pk or nn_opt is True or null_opt is False) else False
                unique = True if (pk or uq_opt) else False
                soft_delete = (cname.lower() == "deleted_at") if sd_opt is None else sd_opt
                if soft_delete:
                    if has_soft_del:
                        raise SqlExtractError(f"{fname}: table {tname!r} cannot have multiple soft_delete columns")
                    has_soft_del = True

                cdef = ColDef(
                    name=cname,
                    pk=pk,
                    not_null=not_null,
                    has_default=def_opt,
                    unique=unique,
                    soft_delete=soft_delete,
                    sql_type=raw_type_opt,
                )
                tstate.baseline_cols.append(cdef)
                tstate.known_col_names[cname.lower()] = cname
                tstate.live_cols[cname.lower()] = ColDef(
                    name=cname,
                    pk=pk,
                    not_null=not_null,
                    has_default=def_opt,
                    unique=unique,
                    soft_delete=soft_delete,
                    sql_type=raw_type_opt,
                )

            pending_fks: list[tuple[str, str, str | None, str | None]] = []
            raw_fks = tbl_obj.get("fks", [])
            if not isinstance(raw_fks, list):
                raise SqlExtractError(f"{fname}: table {tname!r}.fks must be a list")
            for f_idx, fk_obj in enumerate(raw_fks):
                if not isinstance(fk_obj, Mapping):
                    raise SqlExtractError(f"{fname}: table {tname!r} fks[{f_idx}] must be an object")
                allowed_fk = {"col", "ref", "on_delete", "name"}
                unk_fk = set(fk_obj.keys()) - allowed_fk
                if unk_fk:
                    raise SqlExtractError(
                        f"{fname}: unknown key(s) in table {tname!r} fks[{f_idx}]: {', '.join(sorted(unk_fk))}"
                    )
                fk_col_raw = fk_obj.get("col")
                fk_ref_raw = fk_obj.get("ref")
                if not isinstance(fk_col_raw, str) or not isinstance(fk_ref_raw, str):
                    raise SqlExtractError(f"{fname}: table {tname!r} fks[{f_idx}] requires string 'col' and 'ref'")
                on_del_raw = fk_obj.get("on_delete")
                on_del: str | None = None
                if on_del_raw is not None:
                    if not isinstance(on_del_raw, str):
                        raise SqlExtractError(f"{fname}: table {tname!r} fks[{f_idx}].on_delete must be a string")
                    on_del = _normalize_on_delete(on_del_raw, filename=fname, line=None)
                cname_fk = fk_obj.get("name")
                if cname_fk is not None and not isinstance(cname_fk, str):
                    raise SqlExtractError(f"{fname}: table {tname!r} fks[{f_idx}].name must be a string")
                pending_fks.append((fk_col_raw, fk_ref_raw, on_del, cname_fk))

            raw_cons = tbl_obj.get("constraints", [])
            if not isinstance(raw_cons, list):
                raise SqlExtractError(f"{fname}: table {tname!r}.constraints must be a list")
            for k_idx, c_obj in enumerate(raw_cons):
                if not isinstance(c_obj, Mapping):
                    raise SqlExtractError(f"{fname}: table {tname!r} constraints[{k_idx}] must be an object")
                allowed_con = {"name", "kind", "col", "not_valid"}
                unk_con = set(c_obj.keys()) - allowed_con
                if unk_con:
                    raise SqlExtractError(
                        f"{fname}: unknown key(s) in table {tname!r} constraints[{k_idx}]: {', '.join(sorted(unk_con))}"
                    )
                con_name = c_obj.get("name")
                con_kind = c_obj.get("kind")
                con_col = c_obj.get("col")
                not_val = c_obj.get("not_valid", False)
                if (
                    not isinstance(con_name, str)
                    or not isinstance(con_kind, str)
                    or not isinstance(con_col, str)
                    or not isinstance(not_val, bool)
                ):
                    raise SqlExtractError(f"{fname}: invalid constraint entry constraints[{k_idx}] on table {tname!r}")
                if con_kind not in ("check_nn", "fk", "unique"):
                    raise SqlExtractError(f"{fname}: unsupported constraint kind {con_kind!r} on table {tname!r}")
                live_c = tstate.live_cols.get(con_col.lower())
                if live_c is None:
                    raise SqlExtractError(
                        f"{fname}: constraint {con_name!r} references unknown column {tname}.{con_col}"
                    )
                if con_name.lower() in tstate.live_constraints:
                    raise SqlExtractError(f"{fname}: duplicate constraint {con_name!r} on table {tname!r}")
                tstate.live_constraints[con_name.lower()] = ConstraintInfo(
                    name=con_name, kind=con_kind, col=live_c.name, valid=not not_val
                )

            manifest.tables.append((tstate, pending_fks))

    if "releases" in doc:
        raw_rels = doc["releases"]
        if not isinstance(raw_rels, list):
            raise SqlExtractError(f"{fname}: releases must be a list of release objects")
        seen_rels: set[str] = set()
        for r_idx, rel_obj in enumerate(raw_rels):
            if not isinstance(rel_obj, Mapping):
                raise SqlExtractError(f"{fname}: releases[{r_idx}] must be an object")
            allowed_rel = {"name", "reads", "writes", "soft_deletes", "hard_deletes"}
            unk_rel = set(rel_obj.keys()) - allowed_rel
            if unk_rel:
                raise SqlExtractError(
                    f"{fname}: unknown key(s) in releases[{r_idx}]: {', '.join(sorted(unk_rel))}"
                )
            rname_raw = rel_obj.get("name")
            if not isinstance(rname_raw, str):
                raise SqlExtractError(f"{fname}: releases[{r_idx}].name must be a string")
            rname = _validate_sqlm_ident(rname_raw, kind="release", filename=fname)
            if rname.lower() in seen_rels:
                raise SqlExtractError(f"{fname}: duplicate release name {rname!r}")
            seen_rels.add(rname.lower())

            def _parse_tc_list(field_name: str, _obj: Mapping[str, Any] = rel_obj) -> list[tuple[str, str]]:
                raw_list = _obj.get(field_name, [])
                if not isinstance(raw_list, list):
                    raise SqlExtractError(f"{fname}: release {rname!r}.{field_name} must be a list")
                out: list[tuple[str, str]] = []
                for item in raw_list:
                    if not isinstance(item, str) or "." not in item:
                        raise SqlExtractError(
                            f"{fname}: release {rname!r}.{field_name} item {item!r} must be '<table_name>.<col_name>'"
                        )
                    parts = item.split(".")
                    if len(parts) != 2:
                        raise SqlExtractError(
                            f"{fname}: release {rname!r}.{field_name} item {item!r} must have form '<table>.<col>'"
                        )
                    t_part = _validate_sqlm_ident(parts[0].strip(), kind="table", filename=fname)
                    c_part = _validate_sqlm_ident(parts[1].strip(), kind="column", filename=fname)
                    out.append((t_part, c_part))
                return out

            def _parse_t_list(field_name: str, _obj: Mapping[str, Any] = rel_obj) -> list[str]:
                raw_list = _obj.get(field_name, [])
                if not isinstance(raw_list, list):
                    raise SqlExtractError(f"{fname}: release {rname!r}.{field_name} must be a list")
                out: list[str] = []
                for item in raw_list:
                    if not isinstance(item, str):
                        raise SqlExtractError(
                            f"{fname}: release {rname!r}.{field_name} item {item!r} must be a table name string"
                        )
                    out.append(_validate_sqlm_ident(item.strip(), kind="table", filename=fname))
                return out

            manifest.releases.append(
                ReleaseDef(
                    name=rname,
                    reads=_parse_tc_list("reads"),
                    writes=_parse_tc_list("writes"),
                    soft_deletes=_parse_t_list("soft_deletes"),
                    hard_deletes=_parse_t_list("hard_deletes"),
                )
            )

    if "deploy_after" in doc:
        raw_deps = doc["deploy_after"]
        if not isinstance(raw_deps, list):
            raise SqlExtractError(f"{fname}: deploy_after must be a list of objects")
        for d_idx, dep_obj in enumerate(raw_deps):
            if not isinstance(dep_obj, Mapping):
                raise SqlExtractError(f"{fname}: deploy_after[{d_idx}] must be an object")
            allowed_dep = {"after_file", "after_step", "from", "to", "kind", "pods", "min_ready"}
            unk_dep = set(dep_obj.keys()) - allowed_dep
            if unk_dep:
                raise SqlExtractError(
                    f"{fname}: unknown key(s) in deploy_after[{d_idx}]: {', '.join(sorted(unk_dep))}"
                )
            has_file = "after_file" in dep_obj
            has_step = "after_step" in dep_obj
            if has_file == has_step:
                raise SqlExtractError(
                    f"{fname}: deploy_after[{d_idx}] must specify exactly one of 'after_file' or 'after_step'"
                )
            af: str | None = None
            astep: int | None = None
            if has_file:
                af_raw = dep_obj["after_file"]
                if not isinstance(af_raw, str) or not af_raw.strip():
                    raise SqlExtractError(f"{fname}: deploy_after[{d_idx}].after_file must be a non-empty string")
                af = af_raw.strip()
            if has_step:
                as_raw = dep_obj["after_step"]
                if isinstance(as_raw, bool) or not isinstance(as_raw, int) or as_raw < 0:
                    raise SqlExtractError(
                        f"{fname}: deploy_after[{d_idx}].after_step must be a non-negative integer, got {as_raw!r}"
                    )
                astep = as_raw
            frm = dep_obj.get("from")
            to = dep_obj.get("to")
            if not isinstance(frm, str) or not isinstance(to, str):
                raise SqlExtractError(f"{fname}: deploy_after[{d_idx}] requires string 'from' and 'to' release names")
            frm_id = _validate_sqlm_ident(frm, kind="release", filename=fname)
            to_id = _validate_sqlm_ident(to, kind="release", filename=fname)
            if frm_id.lower() == to_id.lower():
                raise SqlExtractError(
                    f"{fname}: deploy_after[{d_idx}] 'from' and 'to' releases must be distinct ({frm_id!r})"
                )
            dep_kind = dep_obj.get("kind", "rolling_deploy")
            if dep_kind not in ("rolling_deploy", "start_deploy", "complete_deploy"):
                raise SqlExtractError(
                    f"{fname}: deploy_after[{d_idx}].kind must be rolling_deploy, start_deploy, or complete_deploy"
                )
            pods_opt: int | None = None
            min_ready_opt: int | None = None
            if "pods" in dep_obj:
                p_raw = dep_obj["pods"]
                if dep_kind != "rolling_deploy":
                    raise SqlExtractError(f"{fname}: deploy_after[{d_idx}].pods is only valid for kind='rolling_deploy'")
                if isinstance(p_raw, bool) or not isinstance(p_raw, int) or p_raw < 1:
                    raise SqlExtractError(f"{fname}: deploy_after[{d_idx}].pods must be an integer >= 1, got {p_raw!r}")
                pods_opt = p_raw
            if "min_ready" in dep_obj:
                m_raw = dep_obj["min_ready"]
                if dep_kind != "rolling_deploy":
                    raise SqlExtractError(
                        f"{fname}: deploy_after[{d_idx}].min_ready is only valid for kind='rolling_deploy'"
                    )
                if isinstance(m_raw, bool) or not isinstance(m_raw, int) or m_raw < 0:
                    raise SqlExtractError(
                        f"{fname}: deploy_after[{d_idx}].min_ready must be a non-negative integer, got {m_raw!r}"
                    )
                min_ready_opt = m_raw
            if pods_opt is not None and min_ready_opt is not None and min_ready_opt > pods_opt:
                raise SqlExtractError(
                    f"{fname}: deploy_after[{d_idx}].min_ready ({min_ready_opt}) cannot exceed pods ({pods_opt})"
                )
            manifest.deploy_after.append(
                DeployAfterRule(
                    after_file=af,
                    after_step=astep,
                    from_rel=frm_id,
                    to_rel=to_id,
                    kind=dep_kind,
                    pods=pods_opt,
                    min_ready=min_ready_opt,
                )
            )

    return manifest


def _normalize_checks(checks: Sequence[str] | str, *, source: str) -> list[str]:
    items: list[str] = []
    if isinstance(checks, str):
        raw_parts = checks.split(",")
    elif isinstance(checks, Sequence):
        raw_parts = []
        for entry in checks:
            if not isinstance(entry, str):
                raise SqlExtractError(f"{source}: check policy name must be a string, got {entry!r}")
            raw_parts.extend(entry.split(","))
    else:
        raise SqlExtractError(f"{source}: invalid checks parameter {checks!r}")

    seen: set[str] = set()
    for part in raw_parts:
        p = part.strip()
        if not p:
            continue
        if p not in SUPPORTED_POLICIES:
            raise SqlExtractError(
                f"{source}: unknown check policy {p!r}; supported policies: {', '.join(SUPPORTED_POLICIES)}"
            )
        if p not in seen:
            seen.add(p)
            items.append(p)
    if not items:
        raise SqlExtractError(f"{source}: checks list cannot be empty")
    return items


# ---------------------------------------------------------------------------
# Core SQL Migration Extractor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SqlInputUnit:
    label: str
    match_names: tuple[str, ...]
    content: str


def _collect_sql_inputs(inputs: Sequence[Path | str] | Path | str) -> list[_SqlInputUnit]:
    if isinstance(inputs, (str, Path)):
        raw_entries: list[Path | str] = [inputs]
    elif isinstance(inputs, Sequence):
        raw_entries = list(inputs)
    else:
        raise SqlExtractError("inputs must be a sequence of file/directory paths or '-'")

    if not raw_entries:
        raise SqlExtractError("no SQL input files or directories provided")

    units: list[_SqlInputUnit] = []
    seen_stdin = False

    for entry in raw_entries:
        if not isinstance(entry, (str, Path)):
            raise SqlExtractError(f"invalid SQL input path {entry!r}")
        entry_str = str(entry)
        if entry_str == "-":
            if seen_stdin:
                raise SqlExtractError("stdin ('-') cannot be specified more than once")
            seen_stdin = True
            try:
                raw_buf = getattr(sys.stdin, "buffer", None)
                if raw_buf is not None:
                    content = raw_buf.read().decode("utf-8")
                else:
                    content = sys.stdin.read()
            except (OSError, UnicodeDecodeError) as e:
                raise SqlExtractError(f"cannot read SQL from stdin: {e}") from e
            units.append(_SqlInputUnit(label="<stdin>", match_names=("-", "<stdin>"), content=content))
            continue

        p = Path(entry)
        if not p.exists():
            raise SqlExtractError(f"SQL input path does not exist: {p}")
        if p.is_dir():
            try:
                sql_files = sorted(
                    (child for child in p.iterdir() if child.is_file() and child.name.lower().endswith(".sql")),
                    key=lambda c: c.name,
                )
            except OSError as e:
                raise SqlExtractError(f"cannot list SQL directory {p}: {e}") from e
            if not sql_files:
                raise SqlExtractError(f"directory contains no .sql migration files: {p}")
            for sf in sql_files:
                try:
                    with open(sf, "r", encoding="utf-8", newline="") as f:
                        content = f.read()
                except (OSError, UnicodeDecodeError) as e:
                    raise SqlExtractError(f"cannot read SQL file {sf}: {e}") from e
                units.append(
                    _SqlInputUnit(
                        label=sf.name,
                        match_names=(sf.name, str(sf)),
                        content=content,
                    )
                )
        elif p.is_file():
            try:
                with open(p, "r", encoding="utf-8", newline="") as f:
                    content = f.read()
            except (OSError, UnicodeDecodeError) as e:
                raise SqlExtractError(f"cannot read SQL file {p}: {e}") from e
            units.append(
                _SqlInputUnit(
                    label=p.name,
                    match_names=(p.name, str(p)),
                    content=content,
                )
            )
        else:
            raise SqlExtractError(f"SQL input path is neither a regular file nor a directory: {p}")

    return units


@dataclass
class _TxState:
    active: bool = False
    start_line: int | None = None
    has_not_valid: bool = False
    has_access_exclusive_alter: bool = False
    has_update: bool = False

    def reset(self, *, active: bool, start_line: int | None) -> None:
        self.active = active
        self.start_line = start_line
        self.has_not_valid = False
        self.has_access_exclusive_alter = False
        self.has_update = False


class _SqlMigrationExtractor:
    def __init__(self, *, dialect: str) -> None:
        self.dialect = dialect
        self.tables_order: list[str] = []  # lower_name keys
        self.tables: dict[str, TableState] = {}  # lower_name -> TableState
        self.table_explicit_schema: dict[str, str] = {}  # lower_name -> explicit_schema_lower
        self.migration_started = False
        self.mig_steps: list[str] = []
        self.mig_step_origins: dict[int, tuple[str, int, str]] = {}
        self.file_end_step: list[tuple[_SqlInputUnit, int]] = []

    # ---- Table / Schema Helpers ----

    def _register_schema_qualifier(
        self,
        table_key: str,
        table_display: str,
        schema_name: str | None,
        *,
        filename: str,
        line: int | None,
        snippet: str | None,
    ) -> None:
        if schema_name is None:
            return
        schema_key = schema_name.lower()
        prev = self.table_explicit_schema.get(table_key)
        if prev is not None and prev != schema_key:
            raise _sql_err(
                filename,
                line,
                f"conflicting schemas {prev!r} and {schema_key!r} for table {table_display!r}",
                snippet,
            )
        self.table_explicit_schema[table_key] = schema_key

    def _parse_table_ref(self, cur: _Cursor) -> tuple[str, str, int]:
        """Parse `[<schema>.]<table>` and return `(table_key_lower, canonical_or_norm_name, line)`."""
        first, line = cur.parse_raw_ident("table or schema")
        if cur.match_punct(".") is not None:
            second, line2 = cur.parse_ident("table")
            if cur.match_punct(".") is not None:
                raise cur.err("more than two name components (<schema>.<table>) are not supported", line=line2)
            tkey = second.lower()
            self._register_schema_qualifier(
                tkey, second, first, filename=cur.filename, line=line, snippet=cur.snippet
            )
            existing = self.tables.get(tkey)
            return tkey, (existing.name if existing is not None else second), line
        _validate_sqlm_ident(first, kind="table", filename=cur.filename, line=line, snippet=cur.snippet)
        tkey = first.lower()
        existing = self.tables.get(tkey)
        return tkey, (existing.name if existing is not None else first), line

    def _require_table(self, tkey: str, tdisplay: str, cur: _Cursor, line: int | None = None) -> TableState:
        tstate = self.tables.get(tkey)
        if tstate is None:
            raise cur.err(f"reference to undeclared table {tdisplay!r}", line=line)
        return tstate

    def _require_live_col(
        self, tstate: TableState, col_name: str, cur: _Cursor, line: int | None = None
    ) -> ColDef:
        cdef = tstate.live_cols.get(col_name.lower())
        if cdef is None:
            raise cur.err(f"column {col_name!r} does not exist on table {tstate.name!r}", line=line)
        return cdef

    # ---- Manifest Loading ----

    def _normalize_sql_type_str(self, raw_type: str, *, context: str) -> str:
        toks = _tokenize_sql(raw_type, context, self.dialect)
        if not toks or any(t.kind in ("PRAGMA_STMT", "PRAGMA_SOFT_DELETE") for t in toks):
            raise SqlExtractError(f"{context}: invalid column SQL type {raw_type!r}")
        tcur = _Cursor(toks, context, 1, raw_type)
        norm = self._parse_sql_type(tcur)
        tcur.ensure_end()
        return norm

    def load_manifest_tables(self, manifest: ManifestData) -> None:
        fname = manifest.source_name
        for tstate, _ in manifest.tables:
            tkey = tstate.name.lower()
            if tkey in self.tables:
                raise SqlExtractError(f"{fname}: duplicate table {tstate.name!r} in manifest")
            for bcol in tstate.baseline_cols:
                if bcol.sql_type is not None:
                    norm_t = self._normalize_sql_type_str(
                        bcol.sql_type, context=f"{fname} ({tstate.name}.{bcol.name}.type)"
                    )
                    bcol.sql_type = norm_t
                    tstate.live_cols[bcol.name.lower()].sql_type = norm_t
            self.tables[tkey] = tstate
            self.tables_order.append(tkey)

        # Resolve manifest FKs in second pass so forward table references in TOML work
        for tstate, pending_fks in manifest.tables:
            for fk_col_raw, fk_ref_raw, on_del, cname_fk in pending_fks:
                cdef = tstate.live_cols.get(fk_col_raw.lower())
                if cdef is None:
                    raise SqlExtractError(
                        f"{fname}: FK column {fk_col_raw!r} not found in table {tstate.name!r}"
                    )
                if "." not in fk_ref_raw or len(fk_ref_raw.split(".")) != 2:
                    raise SqlExtractError(
                        f"{fname}: FK ref {fk_ref_raw!r} on {tstate.name}.{cdef.name} must be '<parent_table>.<parent_col>'"
                    )
                pt_raw, pc_raw = (s.strip() for s in fk_ref_raw.split("."))
                pt_state = self.tables.get(pt_raw.lower())
                if pt_state is None:
                    raise SqlExtractError(
                        f"{fname}: FK on {tstate.name}.{cdef.name} references unknown table {pt_raw!r}"
                    )
                pc_def = pt_state.live_cols.get(pc_raw.lower())
                if pc_def is None:
                    raise SqlExtractError(
                        f"{fname}: FK on {tstate.name}.{cdef.name} references unknown column {pt_state.name}.{pc_raw}"
                    )
                if (tstate.name.lower(), cdef.name.lower()) == (pt_state.name.lower(), pc_def.name.lower()):
                    raise SqlExtractError(
                        f"{fname}: self-column foreign key {tstate.name}.{cdef.name} -> {pt_state.name}.{pc_def.name} is invalid"
                    )
                if cdef.name.lower() in tstate.live_fks:
                    raise SqlExtractError(
                        f"{fname}: multiple foreign keys on {tstate.name}.{cdef.name} are not supported"
                    )
                fk_def = FkDef(
                    col=cdef.name,
                    parent_table=pt_state.name,
                    parent_col=pc_def.name,
                    on_delete=on_del,
                )
                tstate.baseline_fks.append(fk_def)
                tstate.live_fks[cdef.name.lower()] = FkDef(
                    col=cdef.name,
                    parent_table=pt_state.name,
                    parent_col=pc_def.name,
                    on_delete=on_del,
                )
                if cname_fk is not None:
                    if cname_fk.lower() in tstate.live_constraints:
                        raise SqlExtractError(
                            f"{fname}: duplicate constraint name {cname_fk!r} on table {tstate.name!r}"
                        )
                    tstate.live_constraints[cname_fk.lower()] = ConstraintInfo(
                        name=cname_fk, kind="fk", col=cdef.name, valid=True
                    )

    # ---- Processing SQL Files ----

    def process_unit(self, unit: _SqlInputUnit) -> None:
        tokens = _tokenize_sql(unit.content, unit.label, self.dialect)
        items = _split_statements(tokens, unit.label)

        tx = _TxState()

        for item in items:
            if isinstance(item, PragmaDirective):
                if item.directive == "migration_start":
                    self.migration_started = True
                else:
                    self.migration_started = True
                    self.mig_step_origins[len(self.mig_steps)] = (item.filename, item.line, item.raw)
                    self.mig_steps.append(item.directive)
                continue

            self._process_statement(item, tx=tx)

        if tx.active:
            raise _sql_err(
                unit.label,
                tx.start_line,
                "unclosed BEGIN / START TRANSACTION block at end of file",
            )

        self.file_end_step.append((unit, len(self.mig_steps)))

    def _process_statement(
        self,
        stmt: SqlStatement,
        *,
        tx: _TxState,
    ) -> None:
        cur = _Cursor(stmt.tokens, stmt.filename, stmt.line, stmt.snippet)
        first = cur.peek()
        if first is None:
            return

        kw = first.upper

        # Transaction control
        if kw == "BEGIN":
            self._parse_begin(cur)
            if tx.active:
                raise cur.err("nested BEGIN inside an active transaction block", line=stmt.line)
            tx.reset(active=True, start_line=stmt.line)
            return

        if kw == "START":
            self._parse_start_transaction(cur)
            if tx.active:
                raise cur.err("nested START TRANSACTION inside an active transaction block", line=stmt.line)
            tx.reset(active=True, start_line=stmt.line)
            return

        if kw in ("COMMIT", "END"):
            self._parse_commit(cur)
            if not tx.active:
                raise cur.err(f"{kw} without an active transaction block", line=stmt.line)
            tx.reset(active=False, start_line=None)
            return

        if kw == "ROLLBACK":
            raise cur.err("ROLLBACK statement is not allowed in migration script", line=stmt.line)

        if kw in ("SAVEPOINT", "RELEASE"):
            raise cur.err(f"{kw} statement is not supported", line=stmt.line)

        # Harmless session settings
        if kw == "SET":
            self._parse_set_session(cur)
            return

        if kw == "RESET":
            self._parse_reset_session(cur)
            return

        # CREATE TABLE / CREATE [UNIQUE] INDEX
        if kw == "CREATE":
            self._parse_create(cur, tx=tx)
            return

        # ALTER TABLE
        if kw == "ALTER":
            self._parse_alter(cur, tx=tx)
            return

        # UPDATE backfill
        if kw == "UPDATE":
            if self.dialect == "postgres" and tx.active and tx.has_access_exclusive_alter:
                raise cur.err(
                    "UPDATE backfill cannot run in the same PostgreSQL transaction as an ACCESS EXCLUSIVE ALTER TABLE action",
                    line=stmt.line,
                )
            self._parse_update_backfill(cur)
            if tx.active:
                tx.has_update = True
            return

        # Everything else fails closed!
        raise cur.err(f"unsupported SQL statement starting with {first.raw!r}", line=stmt.line)

    # ---- Transaction & Session Statements ----

    def _parse_begin(self, cur: _Cursor) -> None:
        cur.expect_word("BEGIN")
        cur.match_word("TRANSACTION", "WORK")
        self._consume_tx_modes(cur)
        cur.ensure_end()

    def _parse_start_transaction(self, cur: _Cursor) -> None:
        cur.expect_word("START")
        cur.expect_word("TRANSACTION")
        self._consume_tx_modes(cur)
        cur.ensure_end()

    def _consume_tx_modes(self, cur: _Cursor) -> None:
        while not cur.at_end():
            if cur.match_word("ISOLATION") is not None:
                cur.expect_word("LEVEL")
                if cur.match_word("READ") is not None:
                    if cur.match_word("COMMITTED", "UNCOMMITTED") is None:
                        raise cur.err("invalid ISOLATION LEVEL READ mode")
                elif cur.match_word("REPEATABLE") is not None:
                    cur.expect_word("READ")
                elif cur.match_word("SERIALIZABLE") is None:
                    raise cur.err("invalid ISOLATION LEVEL")
            elif cur.match_word("READ") is not None:
                if cur.match_word("WRITE", "ONLY") is None:
                    raise cur.err("expected READ WRITE or READ ONLY")
            elif cur.match_word("NOT") is not None:
                cur.expect_word("DEFERRABLE")
            elif cur.match_word("DEFERRABLE") is not None:
                pass
            else:
                break
            cur.match_punct(",")

    def _parse_commit(self, cur: _Cursor) -> None:
        cur.advance()  # COMMIT | END
        cur.match_word("TRANSACTION", "WORK")
        if cur.match_word("AND") is not None:
            if cur.match_word("NO") is not None:
                cur.expect_word("CHAIN")
            else:
                chain_tok = cur.match_word("CHAIN")
                if chain_tok is not None:
                    raise cur.err(
                        "COMMIT/END AND CHAIN implicitly starts a new transaction and is not supported; use COMMIT [AND NO CHAIN]",
                        line=chain_tok.line,
                    )
                cur.expect_word("NO")
        cur.ensure_end()

    def _parse_set_session(self, cur: _Cursor) -> None:
        cur.expect_word("SET")
        if cur.match_word("LOCAL", "SESSION") is not None:
            pass
        elif cur.match_op("@@") is not None:
            scope_tok = cur.peek()
            if scope_tok is not None and scope_tok.upper in ("SESSION", "LOCAL") and cur.peek(1) is not None and cur.peek(1).is_punct("."):
                cur.advance()
                cur.advance()
            elif scope_tok is not None and scope_tok.upper == "GLOBAL":
                raise cur.err("SET @@GLOBAL is not allowed in migration script")

        var_tok = cur.peek()
        if var_tok is None or var_tok.kind not in ("WORD", "QIDENT"):
            raise cur.err("expected session parameter name after SET")
        cur.advance()
        var_name = var_tok.value.lower()
        if var_name not in _HARMLESS_SET_VARS:
            raise cur.err(f"unsupported or unsafe SET parameter {var_tok.raw!r}")

        if cur.match_op("=") is None and cur.match_word("TO") is None:
            raise cur.err(f"expected '=' or 'TO' after SET {var_tok.raw}")

        if cur.at_end():
            raise cur.err(f"missing value in SET {var_tok.raw}")
        # Validate single literal value (string/word/DEFAULT or optionally signed number)
        val_toks = cur.tokens[cur.pos :]
        cur.pos = len(cur.tokens)
        valid_val = (
            (len(val_toks) == 1 and val_toks[0].kind in ("STRING", "NUMBER", "WORD"))
            or (len(val_toks) == 2 and (val_toks[0].is_op("-") or val_toks[0].is_op("+")) and val_toks[1].kind == "NUMBER")
        )
        if not valid_val:
            raise cur.err(
                f"expected single literal value in SET {var_tok.raw}, got {' '.join(t.raw for t in val_toks)!r}"
            )

    def _parse_reset_session(self, cur: _Cursor) -> None:
        cur.expect_word("RESET")
        var_tok = cur.peek()
        if var_tok is None or var_tok.kind not in ("WORD", "QIDENT"):
            raise cur.err("expected session parameter name after RESET")
        cur.advance()
        if var_tok.value.lower() not in _HARMLESS_SET_VARS:
            raise cur.err(f"unsupported RESET parameter {var_tok.raw!r}")
        cur.ensure_end()

    # ---- CREATE Statements ----

    def _parse_create(self, cur: _Cursor, *, tx: _TxState) -> None:
        cur.expect_word("CREATE")
        nxt = cur.peek()
        if nxt is None:
            raise cur.err("incomplete CREATE statement")

        if nxt.is_word("TABLE"):
            self._parse_create_table(cur)
            return

        if nxt.is_word("UNIQUE") or nxt.is_word("INDEX"):
            self._parse_create_index(cur, tx=tx)
            return

        raise cur.err(f"unsupported CREATE {nxt.raw.upper()} statement")

    # ---- CREATE TABLE ----

    def _parse_create_table(self, cur: _Cursor) -> None:
        cur.expect_word("TABLE")
        if cur.match_word("IF") is not None:
            cur.expect_word("NOT")
            cur.expect_word("EXISTS")

        tkey, tname, tline = self._parse_table_ref(cur)
        if tkey in self.tables:
            raise cur.err(f"duplicate CREATE TABLE for already-declared table {tname!r}", line=tline)

        if cur.match_word("AS", "LIKE", "PARTITION") is not None:
            raise cur.err("CREATE TABLE AS / LIKE / PARTITION OF is not supported")

        lparen = cur.expect_punct("(")
        # Split body tokens up to matching `)` at depth 0, tracking line numbers for `-- xiryu: soft_delete`
        body_raw_slice = self._extract_create_table_raw_body(cur, lparen)
        self._consume_create_table_options(cur)
        cur.ensure_end()

        tstate = TableState(name=tname)
        # Provisionally register table so self-referential FKs (`REFERENCES t(id)`) resolve cleanly
        self.tables[tkey] = tstate
        self.tables_order.append(tkey)

        try:
            self._populate_created_table(tstate, body_raw_slice, cur)
        except Exception:
            self.tables.pop(tkey, None)
            if self.tables_order and self.tables_order[-1] == tkey:
                self.tables_order.pop()
            raise

    def _extract_create_table_raw_body(self, cur: _Cursor, lparen_tok: Token) -> list[Token]:
        # Walk cur.tokens to find matching closing `)` so cursor advances cleanly,
        # while simultaneously slicing cur.raw_tokens (which includes PRAGMA_SOFT_DELETE)!
        depth = 1
        close_tok: Token | None = None
        while not cur.at_end():
            t = cur.advance()
            if t.is_punct("("):
                depth += 1
            elif t.is_punct(")"):
                depth -= 1
                if depth == 0:
                    close_tok = t
                    break
        if close_tok is None:
            raise cur.err("unclosed '(' in CREATE TABLE definition", line=lparen_tok.line)

        raw_start = cur.raw_tokens.index(lparen_tok) + 1
        raw_end = cur.raw_tokens.index(close_tok)
        return cur.raw_tokens[raw_start:raw_end]

    def _consume_create_table_options(self, cur: _Cursor) -> None:
        while not cur.at_end():
            if cur.match_word("WITHOUT") is not None:
                cur.expect_word("OIDS")
            elif cur.match_word("WITH") is not None:
                self._skip_balanced_parens(cur)
            elif cur.match_word("TABLESPACE") is not None:
                cur.parse_raw_ident("tablespace")
            elif cur.match_word("ENGINE", "ROW_FORMAT") is not None:
                cur.match_op("=")
                cur.parse_raw_ident("table option")
            elif cur.match_word("DEFAULT") is not None:
                if cur.match_word("CHARACTER") is not None:
                    cur.expect_word("SET")
                elif cur.match_word("CHARSET", "COLLATE") is None:
                    raise cur.err("unsupported DEFAULT table option after CREATE TABLE")
                cur.match_op("=")
                cur.parse_raw_ident("charset/collation")
            elif cur.match_word("CHARACTER") is not None:
                cur.expect_word("SET")
                cur.match_op("=")
                cur.parse_raw_ident("charset")
            elif cur.match_word("CHARSET", "COLLATE") is not None:
                cur.match_op("=")
                cur.parse_raw_ident("charset/collation")
            elif cur.match_word("AUTO_INCREMENT") is not None:
                cur.match_op("=")
                nt = cur.peek()
                if nt is None or nt.kind != "NUMBER":
                    raise cur.err("expected integer after table AUTO_INCREMENT")
                cur.advance()
            elif cur.match_word("COMMENT") is not None:
                cur.match_op("=")
                st = cur.peek()
                if st is None or st.kind != "STRING":
                    raise cur.err("expected string literal after table COMMENT")
                cur.advance()
            elif cur.match_punct(",") is not None:
                continue
            else:
                bad = cur.peek()
                assert bad is not None
                raise cur.err(f"unsupported CREATE TABLE clause {bad.raw!r}", line=bad.line)

    def _skip_balanced_parens(self, cur: _Cursor) -> list[Token]:
        lp = cur.expect_punct("(")
        inner: list[Token] = []
        depth = 1
        while not cur.at_end():
            t = cur.advance()
            if t.is_punct("("):
                depth += 1
                inner.append(t)
            elif t.is_punct(")"):
                depth -= 1
                if depth == 0:
                    return inner
                inner.append(t)
            else:
                inner.append(t)
        raise cur.err("unclosed '('", line=lp.line)

    def _split_top_level_items_with_pragmas(
        self, raw_body: Sequence[Token], cur: _Cursor
    ) -> tuple[list[list[Token]], list[bool], set[str]]:
        """Split `CREATE TABLE (...)` items on top-level commas while attaching `-- xiryu: soft_delete`
        both when placed after the trailing comma on the same line and when placed before an item."""
        items: list[list[Token]] = []
        item_soft_delete: list[bool] = []
        named_soft_deletes: set[str] = set()

        cur_item: list[Token] = []
        cur_sd = False
        last_comma_line: int | None = None
        depth = 0

        for tok in raw_body:
            if tok.kind == "PRAGMA_SOFT_DELETE":
                if tok.value:
                    target = tok.value.split(".")[-1].lower()
                    named_soft_deletes.add(target)
                elif not cur_item and items and last_comma_line == tok.line:
                    item_soft_delete[-1] = True
                else:
                    cur_sd = True
                continue

            if tok.is_punct("("):
                depth += 1
                cur_item.append(tok)
            elif tok.is_punct(")"):
                depth -= 1
                cur_item.append(tok)
            elif tok.is_punct(",") and depth == 0:
                if not cur_item:
                    raise cur.err("empty item in CREATE TABLE column/constraint list", line=tok.line)
                items.append(cur_item)
                item_soft_delete.append(cur_sd)
                cur_item = []
                cur_sd = False
                last_comma_line = tok.line
            else:
                cur_item.append(tok)

        if cur_item:
            items.append(cur_item)
            item_soft_delete.append(cur_sd)
        elif cur_sd:
            raise cur.err("dangling -- xiryu: soft_delete at end of CREATE TABLE")

        return items, item_soft_delete, named_soft_deletes

    def _is_table_constraint_item(self, item_tokens: Sequence[Token]) -> bool:
        if not item_tokens:
            return False
        t0 = item_tokens[0]
        if t0.kind != "WORD":
            return False
        w0 = t0.upper
        if w0 in ("CONSTRAINT", "FOREIGN", "CHECK"):
            return True
        if w0 == "PRIMARY":
            return len(item_tokens) >= 2 and item_tokens[1].is_word("KEY")
        if w0 == "UNIQUE":
            if len(item_tokens) >= 2 and (
                item_tokens[1].is_punct("(") or item_tokens[1].upper in ("INDEX", "KEY")
            ):
                return True
            if len(item_tokens) >= 3 and item_tokens[2].is_punct("("):
                return True
            return False
        if w0 in ("INDEX", "KEY"):
            if len(item_tokens) >= 2 and item_tokens[1].is_punct("("):
                return True
            if len(item_tokens) >= 3 and item_tokens[2].is_punct("("):
                return True
            return False
        if w0 in ("FULLTEXT", "SPATIAL", "EXCLUDE"):
            return True
        return False

    def _populate_created_table(
        self, tstate: TableState, raw_body: Sequence[Token], parent_cur: _Cursor
    ) -> None:
        items, item_sd_flags, named_sds = self._split_top_level_items_with_pragmas(raw_body, parent_cur)
        if not items:
            raise parent_cur.err(f"CREATE TABLE {tstate.name!r} must declare at least one column")

        explicit_null_cols: set[str] = set()
        pending_fks: list[tuple[str, str, str, str | None, str | None, int]] = []
        pending_table_constraints: list[list[Token]] = []

        # Pass 1: parse all column definitions
        for item_toks, has_sd_pragma in zip(items, item_sd_flags):
            if self._is_table_constraint_item(item_toks):
                if has_sd_pragma:
                    raise _sql_err(
                        parent_cur.filename,
                        item_toks[0].line,
                        "-- xiryu: soft_delete must annotate a column definition, not a table constraint",
                        _tokens_snippet(item_toks),
                    )
                pending_table_constraints.append(item_toks)
                continue

            ic = _Cursor(item_toks, parent_cur.filename, item_toks[0].line, _tokens_snippet(item_toks))
            parsed = self._parse_column_def(ic, allow_pk=True, allow_fk=True)
            ic.ensure_end()

            ckey = parsed.name.lower()
            if ckey in tstate.live_cols:
                raise ic.err(f"duplicate column {parsed.name!r} in CREATE TABLE {tstate.name!r}", line=parsed.line)
            if parsed.pk and any(c.pk for c in tstate.baseline_cols):
                raise ic.err(
                    f"multiple PRIMARY KEY columns in table {tstate.name!r} are not supported",
                    line=parsed.line,
                )

            is_sd = has_sd_pragma or (ckey in named_sds) or (ckey == "deleted_at")
            named_sds.discard(ckey)
            if is_sd and any(c.soft_delete for c in tstate.baseline_cols):
                raise ic.err(f"table {tstate.name!r} cannot declare multiple soft_delete columns", line=parsed.line)

            if parsed.explicit_null or parsed.default_is_null:
                explicit_null_cols.add(ckey)

            cdef = ColDef(
                name=parsed.name,
                pk=parsed.pk,
                not_null=parsed.not_null,
                has_default=parsed.has_default,
                unique=parsed.unique,
                soft_delete=is_sd,
                sql_type=parsed.sql_type,
            )
            tstate.baseline_cols.append(cdef)
            tstate.known_col_names[ckey] = parsed.name
            tstate.live_cols[ckey] = ColDef(
                name=parsed.name,
                pk=parsed.pk,
                not_null=parsed.not_null,
                has_default=parsed.has_default,
                unique=parsed.unique,
                soft_delete=is_sd,
                sql_type=parsed.sql_type,
            )

            for con_name, con_kind in parsed.named_constraints:
                self._record_constraint(tstate, con_name, con_kind, parsed.name, valid=True, cur=ic, line=parsed.line)

            if parsed.inline_fk is not None:
                pt_key, pt_disp, pc_opt, on_del, fk_cname = parsed.inline_fk
                pending_fks.append((parsed.name, pt_key, pt_disp + ("." + pc_opt if pc_opt else ""), on_del, fk_cname, parsed.line))

        if not tstate.baseline_cols:
            raise parent_cur.err(f"CREATE TABLE {tstate.name!r} must declare at least one column")

        if named_sds:
            missing_sd = ", ".join(sorted(named_sds))
            raise parent_cur.err(
                f"-- xiryu: soft_delete references unknown column(s) {missing_sd} in table {tstate.name!r}"
            )

        # Pass 2: parse table-level constraints
        for tc_toks in pending_table_constraints:
            tc = _Cursor(tc_toks, parent_cur.filename, tc_toks[0].line, _tokens_snippet(tc_toks))
            self._parse_create_table_constraint(
                tc,
                tstate,
                explicit_null_cols=explicit_null_cols,
                pending_fks=pending_fks,
            )
            tc.ensure_end()

        # Pass 3: resolve & register FKs
        for col_name, pt_key, pt_pc_spec, on_del, fk_cname, fk_line in pending_fks:
            if "." in pt_pc_spec:
                pt_disp, pc_raw = pt_pc_spec.split(".", 1)
            else:
                pt_disp, pc_raw = pt_pc_spec, ""
            pt_state = self._require_table(pt_key, pt_disp, parent_cur, line=fk_line)
            pc_def = self._resolve_parent_fk_col(pt_state, pc_raw or None, parent_cur, line=fk_line)

            if (tstate.name.lower(), col_name.lower()) == (pt_state.name.lower(), pc_def.name.lower()):
                raise parent_cur.err(
                    f"self-column foreign key {tstate.name}.{col_name} -> {pt_state.name}.{pc_def.name} is invalid",
                    line=fk_line,
                )
            if col_name.lower() in tstate.live_fks:
                raise parent_cur.err(
                    f"multiple foreign keys on column {tstate.name}.{col_name} are not supported",
                    line=fk_line,
                )

            parent_in_baseline = any(bc.name.lower() == pc_def.name.lower() for bc in pt_state.baseline_cols)
            fk_obj = FkDef(
                col=col_name,
                parent_table=pt_state.name,
                parent_col=pc_def.name,
                on_delete=on_del,
            )
            tstate.live_fks[col_name.lower()] = FkDef(
                col=col_name,
                parent_table=pt_state.name,
                parent_col=pc_def.name,
                on_delete=on_del,
            )
            if fk_cname is not None:
                self._record_constraint(tstate, fk_cname, "fk", col_name, valid=True, cur=parent_cur, line=fk_line)

            if not self.migration_started or parent_in_baseline:
                tstate.baseline_fks.append(fk_obj)
            else:
                step = f"add_fk {tstate.name}.{col_name} -> {pt_state.name}.{pc_def.name}"
                if on_del is not None:
                    step += f" on_delete {on_del}"
                self.mig_steps.append(step)

    def _resolve_parent_fk_col(
        self, pt_state: TableState, pc_name: str | None, cur: _Cursor, *, line: int | None
    ) -> ColDef:
        if pc_name is not None:
            return self._require_live_col(pt_state, pc_name, cur, line=line)
        pk_cols = [c for c in pt_state.live_cols.values() if c.pk]
        if len(pk_cols) != 1:
            raise cur.err(
                f"REFERENCES {pt_state.name} omits target column, and {pt_state.name!r} has no single PRIMARY KEY",
                line=line,
            )
        return pk_cols[0]

    def _record_constraint(
        self,
        tstate: TableState,
        cname: str,
        kind: str,
        col: str,
        *,
        valid: bool,
        cur: _Cursor,
        line: int | None,
    ) -> None:
        ckey = cname.lower()
        if ckey in tstate.live_constraints:
            raise cur.err(f"duplicate constraint name {cname!r} on table {tstate.name!r}", line=line)
        tstate.live_constraints[ckey] = ConstraintInfo(name=cname, kind=kind, col=col, valid=valid)

    def _set_baseline_col_attr(self, tstate: TableState, col_lower: str, **updates: Any) -> None:
        live_c = tstate.live_cols[col_lower]
        for bcol in tstate.baseline_cols:
            if bcol.name.lower() == col_lower:
                for k, v in updates.items():
                    setattr(bcol, k, v)
                    setattr(live_c, k, v)
                return

    def _parse_create_table_constraint(
        self,
        cur: _Cursor,
        tstate: TableState,
        *,
        explicit_null_cols: set[str],
        pending_fks: list[tuple[str, str, str, str | None, str | None, int]],
    ) -> None:
        cname: str | None = None
        if cur.match_word("CONSTRAINT") is not None:
            cname, _ = cur.parse_raw_ident("constraint name")

        if cur.match_word("PRIMARY") is not None:
            line = cur.cur_line()
            cur.expect_word("KEY")
            cols = self._parse_single_or_multi_col_parens(cur, kind="PRIMARY KEY", allow_multi=False)
            col_def = self._require_live_col(tstate, cols[0], cur, line=line)
            if any(c.pk for c in tstate.baseline_cols):
                raise cur.err(f"multiple PRIMARY KEY declarations in table {tstate.name!r}", line=line)
            if col_def.name.lower() in explicit_null_cols:
                raise cur.err(
                    f"PRIMARY KEY column {tstate.name}.{col_def.name} cannot be declared NULL / DEFAULT NULL",
                    line=line,
                )
            self._set_baseline_col_attr(tstate, col_def.name.lower(), pk=True, not_null=True, unique=True)
            if cname is not None:
                self._record_constraint(tstate, cname, "pk", col_def.name, valid=True, cur=cur, line=line)
            return

        if cur.match_word("UNIQUE") is not None:
            line = cur.cur_line()
            cur.match_word("INDEX", "KEY")
            idx_name: str | None = None
            if cur.peek() is not None and not cur.peek().is_punct("("):
                idx_name, _ = cur.parse_raw_ident("unique index name")
            cols = self._parse_single_or_multi_col_parens(cur, kind="UNIQUE", allow_multi=False)
            if cur.match_word("USING") is not None:
                cur.parse_raw_ident("index method")
            col_def = self._require_live_col(tstate, cols[0], cur, line=line)
            self._set_baseline_col_attr(tstate, col_def.name.lower(), unique=True)
            eff_name = cname or idx_name
            if eff_name is not None:
                self._record_constraint(tstate, eff_name, "unique", col_def.name, valid=True, cur=cur, line=line)
            return

        if cur.match_word("FOREIGN") is not None:
            line = cur.cur_line()
            cur.expect_word("KEY")
            if cur.peek() is not None and not cur.peek().is_punct("("):
                cur.parse_raw_ident("foreign key index name")
            cols = self._parse_single_or_multi_col_parens(cur, kind="FOREIGN KEY", allow_multi=False)
            col_def = self._require_live_col(tstate, cols[0], cur, line=line)
            pt_key, pt_disp, pc_opt, on_del, not_valid = self._parse_references_clause(cur, allow_not_valid=False)
            assert not not_valid
            spec = f"{pt_disp}.{pc_opt}" if pc_opt is not None else pt_disp
            pending_fks.append((col_def.name, pt_key, spec, on_del, cname, line))
            return

        if cur.match_word("CHECK") is not None:
            line = cur.cur_line()
            chk_col = self._parse_check_is_not_null(cur, tstate=tstate)
            self._set_baseline_col_attr(tstate, chk_col.lower(), not_null=True)
            if cname is not None:
                self._record_constraint(tstate, cname, "check_nn", chk_col, valid=True, cur=cur, line=line)
            return

        if cname is None and cur.match_word("INDEX", "KEY") is not None:
            # MySQL inline non-unique secondary index inside CREATE TABLE
            line = cur.cur_line()
            if cur.peek() is not None and not cur.peek().is_punct("("):
                cur.parse_raw_ident("index name")
            if cur.match_word("USING") is not None:
                cur.parse_raw_ident("index method")
            cols = self._parse_single_or_multi_col_parens(cur, kind="INDEX", allow_multi=True)
            for c in cols:
                self._require_live_col(tstate, c, cur, line=line)
            if cur.match_word("USING") is not None:
                cur.parse_raw_ident("index method")
            return

        bad = cur.peek()
        raise cur.err(f"unsupported table constraint {bad.raw if bad else ''!r}")

    # ---- Column Definition & SQL Type Parser ----

    @dataclass
    class _ParsedColDef:
        name: str
        line: int
        sql_type: str
        pk: bool
        not_null: bool
        explicit_null: bool
        has_default: bool
        default_is_null: bool
        unique: bool
        inline_fk: tuple[str, str, str | None, str | None, str | None] | None
        named_constraints: list[tuple[str, str]]
        had_explicit_nullability: bool
        had_explicit_default: bool
        had_explicit_unique: bool

    def _parse_column_def(
        self,
        cur: _Cursor,
        *,
        allow_pk: bool,
        allow_fk: bool,
        in_alter: bool = False,
    ) -> _ParsedColDef:
        col_name, col_line = cur.parse_ident("column")
        base_type = self._parse_sql_type(cur)

        is_serial = base_type in _SERIAL_TYPES
        if in_alter and is_serial:
            raise cur.err(
                "adding/altering a SERIAL column rewrites the table under ACCESS EXCLUSIVE lock",
                line=col_line,
            )
        pk = False
        explicit_nn = False
        explicit_null = False
        has_default = is_serial
        default_is_null = False
        explicit_default = False
        unique = False
        explicit_unique = False
        inline_fk: tuple[str, str, str | None, str | None, str | None] | None = None
        named_constraints: list[tuple[str, str]] = []

        while not cur.at_end():
            # Stop before table-level ALTER TABLE trailing ALGORITHM / LOCK clauses
            nxt = cur.peek()
            assert nxt is not None
            if nxt.upper in ("ALGORITHM", "LOCK"):
                break

            con_name: str | None = None
            if cur.match_word("CONSTRAINT") is not None:
                con_name, _ = cur.parse_raw_ident("constraint name")

            if cur.match_word("PRIMARY") is not None:
                cur.expect_word("KEY")
                if in_alter:
                    raise cur.err(
                        "inline UNIQUE/PRIMARY KEY in ALTER TABLE creates a blocking index under lock; use CREATE UNIQUE INDEX CONCURRENTLY or LOCK=NONE",
                        line=nxt.line,
                    )
                if not allow_pk:
                    raise cur.err(f"PRIMARY KEY on column {col_name!r} is not supported in this context")
                pk = True
                if con_name is not None:
                    named_constraints.append((con_name, "pk"))
                continue

            if cur.match_word("NOT") is not None:
                cur.expect_word("NULL")
                explicit_nn = True
                continue

            if cur.match_word("NULL") is not None:
                explicit_null = True
                continue

            if cur.match_word("UNIQUE") is not None:
                cur.match_word("KEY")
                if in_alter:
                    raise cur.err(
                        "inline UNIQUE/PRIMARY KEY in ALTER TABLE creates a blocking index under lock; use CREATE UNIQUE INDEX CONCURRENTLY or LOCK=NONE",
                        line=nxt.line,
                    )
                unique = True
                explicit_unique = True
                if con_name is not None:
                    named_constraints.append((con_name, "unique"))
                continue

            if cur.match_word("AUTO_INCREMENT") is not None:
                has_default = True
                explicit_default = True
                continue

            if cur.match_word("GENERATED") is not None:
                if in_alter:
                    raise cur.err(
                        "GENERATED ALWAYS AS (...) STORED / AS IDENTITY in ALTER TABLE rewrites or locks the table",
                        line=nxt.line,
                    )
                if cur.match_word("ALWAYS") is not None:
                    pass
                elif cur.match_word("BY") is not None:
                    cur.expect_word("DEFAULT")
                else:
                    raise cur.err("expected ALWAYS or BY DEFAULT after GENERATED")
                cur.expect_word("AS")
                if cur.match_word("IDENTITY") is not None:
                    if cur.peek() is not None and cur.peek().is_punct("("):
                        self._skip_balanced_parens(cur)
                    explicit_nn = True
                    has_default = True
                    explicit_default = True
                elif cur.peek() is not None and cur.peek().is_punct("("):
                    self._skip_balanced_parens(cur)
                    cur.match_word("STORED", "VIRTUAL")
                    has_default = True
                    explicit_default = True
                else:
                    raise cur.err("unsupported GENERATED clause")
                continue

            if cur.match_word("DEFAULT") is not None:
                expr_toks = self._parse_default_expr(cur)
                if in_alter and not self._is_constant_literal_default(expr_toks):
                    raise cur.err(
                        "non-constant/potentially volatile DEFAULT expression in ALTER TABLE may rewrite table under lock",
                        line=nxt.line,
                    )
                explicit_default = True
                if self._expr_is_null(expr_toks):
                    default_is_null = True
                    has_default = False
                else:
                    default_is_null = False
                    has_default = True
                continue

            if cur.match_word("REFERENCES") is not None:
                if not allow_fk:
                    raise cur.err(f"inline REFERENCES on column {col_name!r} is not supported in this action")
                if inline_fk is not None:
                    raise cur.err(f"duplicate REFERENCES clause on column {col_name!r}")
                # Back up 1 token so `_parse_references_clause` consumes `REFERENCES`
                cur.pos -= 1
                pt_key, pt_disp, pc_opt, on_del, not_val = self._parse_references_clause(cur, allow_not_valid=False)
                assert not not_val
                inline_fk = (pt_key, pt_disp, pc_opt, on_del, con_name)
                continue

            if cur.match_word("CHECK") is not None:
                if in_alter:
                    if self.dialect == "mysql":
                        raise cur.err(
                            "MySQL ADD CHECK evaluates rows across the table (inline CHECK constraint in ALTER TABLE ... ADD COLUMN is not supported)",
                            line=nxt.line,
                        )
                    raise cur.err(
                        "inline CHECK constraint in ALTER TABLE ... ADD COLUMN is not supported; use ALTER TABLE ... ADD CONSTRAINT ... CHECK (...) NOT VALID",
                        line=nxt.line,
                    )
                chk_col = self._parse_check_is_not_null(cur, expected_col=col_name)
                assert chk_col.lower() == col_name.lower()
                explicit_nn = True
                if con_name is not None:
                    named_constraints.append((con_name, "check_nn"))
                continue

            if con_name is not None:
                raise cur.err(f"unsupported constraint following CONSTRAINT {con_name!r}")

            if cur.match_word("COLLATE") is not None:
                cur.parse_raw_ident("collation")
                continue

            if cur.match_word("CHARACTER") is not None:
                cur.expect_word("SET")
                cur.parse_raw_ident("charset")
                continue

            if cur.match_word("CHARSET") is not None:
                cur.parse_raw_ident("charset")
                continue

            if cur.match_word("COMMENT") is not None:
                st = cur.peek()
                if st is None or st.kind != "STRING":
                    raise cur.err("expected string literal after COMMENT")
                cur.advance()
                continue

            if cur.match_word("ON") is not None:
                cur.expect_word("UPDATE")
                if cur.match_word("CURRENT_TIMESTAMP", "NOW", "LOCALTIMESTAMP") is None:
                    raise cur.err("expected CURRENT_TIMESTAMP after column ON UPDATE")
                if cur.peek() is not None and cur.peek().is_punct("("):
                    self._skip_balanced_parens(cur)
                continue

            if cur.match_word("FIRST") is not None:
                continue

            if cur.match_word("AFTER") is not None:
                cur.parse_ident("column")
                continue

            raise cur.err(f"unsupported column modifier {nxt.raw!r}", line=nxt.line)

        if explicit_null and (explicit_nn or pk or is_serial):
            raise cur.err(f"contradictory NULL and NOT NULL / PRIMARY KEY / SERIAL on column {col_name!r}", line=col_line)
        if default_is_null and (explicit_nn or pk or is_serial):
            raise cur.err(f"column {col_name!r} cannot combine NOT NULL / PRIMARY KEY with DEFAULT NULL", line=col_line)

        not_null = pk or explicit_nn or is_serial
        if pk:
            unique = True

        return self._ParsedColDef(
            name=col_name,
            line=col_line,
            sql_type=base_type,
            pk=pk,
            not_null=not_null,
            explicit_null=explicit_null,
            has_default=has_default,
            default_is_null=default_is_null,
            unique=unique,
            inline_fk=inline_fk,
            named_constraints=named_constraints,
            had_explicit_nullability=(explicit_nn or explicit_null or pk),
            had_explicit_default=explicit_default,
            had_explicit_unique=explicit_unique,
        )

    def _parse_sql_type(self, cur: _Cursor) -> str:
        tok = cur.peek()
        if tok is None or tok.kind not in ("WORD", "QIDENT"):
            got = tok.raw if tok is not None else "EOF"
            raise cur.err(f"expected column SQL data type, got {got!r}")
        if tok.kind == "WORD" and tok.upper in _TYPE_DISALLOWED_STARTERS:
            raise cur.err(f"missing column SQL data type before {tok.raw!r}")

        cur.advance()
        parts = [tok.value.lower()]

        # Optional schema-qualified custom type `<schema>.<type>`
        if cur.match_punct(".") is not None:
            t2, _ = cur.parse_raw_ident("type name")
            parts = [f"{parts[0]}.{t2.lower()}"]

        lead = parts[0]
        if lead == "double" and cur.match_word("PRECISION") is not None:
            parts.append("precision")
        elif lead in ("character", "char", "nchar", "bit") and cur.match_word("VARYING") is not None:
            parts.append("varying")
        elif lead == "national":
            nat_t = cur.match_word("CHARACTER", "CHAR")
            if nat_t is not None:
                parts.append(nat_t.value.lower())
                if cur.match_word("VARYING") is not None:
                    parts.append("varying")
        elif lead == "long":
            long_t = cur.match_word("VARCHAR", "VARBINARY")
            if long_t is not None:
                parts.append(long_t.value.lower())

        # Optional `(len, scale)` or `('a', 'b')`
        if cur.peek() is not None and cur.peek().is_punct("("):
            inner = self._skip_balanced_parens(cur)
            if not inner:
                raise cur.err("empty type parameter list '()'")
            inner_str = "".join(
                t.raw if t.kind == "STRING" else (t.value.lower() if t.kind in ("WORD", "QIDENT", "NUMBER") else t.raw)
                for t in inner
            )
            parts[-1] = f"{parts[-1]}({inner_str})"

        # Optional `WITH TIME ZONE` / `WITHOUT TIME ZONE`
        if lead in ("timestamp", "time"):
            if cur.match_word("WITH") is not None:
                cur.expect_word("TIME")
                cur.expect_word("ZONE")
                parts.append("tz")
            elif cur.match_word("WITHOUT") is not None:
                cur.expect_word("TIME")
                cur.expect_word("ZONE")
                parts.append("without tz")

        # Optional MySQL `UNSIGNED` / `ZEROFILL`
        while True:
            mod = cur.match_word("UNSIGNED", "ZEROFILL")
            if mod is None:
                break
            parts.append(mod.value.lower())

        # Optional Postgres array brackets `[]` / `[N]`
        while cur.match_punct("[") is not None:
            arr_dim = ""
            if cur.peek() is not None and cur.peek().kind == "NUMBER":
                arr_dim = cur.advance().value
            cur.expect_punct("]")
            parts.append(f"[{arr_dim}]")

        return " ".join(parts)

    def _parse_default_expr(self, cur: _Cursor) -> list[Token]:
        expr: list[Token] = []
        depth = 0
        while not cur.at_end():
            tok = cur.peek()
            assert tok is not None
            if depth == 0:
                if tok.is_punct(",") or tok.is_punct(")"):
                    break
                if tok.kind == "WORD":
                    up = tok.upper
                    # Allow `NULL` when it is the very first token of `DEFAULT NULL`!
                    if up == "NULL" and not expr:
                        expr.append(cur.advance())
                        # Allow optional Postgres cast `DEFAULT NULL::text` / `DEFAULT NULL::varchar(10)`
                        while cur.peek() is not None and cur.peek().is_op("::"):
                            expr.append(cur.advance())
                            cast_t = cur.peek()
                            if cast_t is None or cast_t.kind not in ("WORD", "QIDENT"):
                                raise cur.err("expected type name after '::'")
                            expr.append(cur.advance())
                            if cur.peek() is not None and cur.peek().is_punct("("):
                                lp_cast = cur.advance()
                                expr.append(lp_cast)
                                cdepth = 1
                                while not cur.at_end() and cdepth > 0:
                                    ct = cur.advance()
                                    if ct.is_punct("("):
                                        cdepth += 1
                                    elif ct.is_punct(")"):
                                        cdepth -= 1
                                    expr.append(ct)
                                if cdepth != 0:
                                    raise cur.err("unbalanced parentheses in DEFAULT cast", line=lp_cast.line)
                        break
                    # Allow type word immediately following `::` cast!
                    if expr and expr[-1].is_op("::"):
                        expr.append(cur.advance())
                        if cur.peek() is not None and cur.peek().is_punct("("):
                            expr.append(cur.advance())
                            depth += 1
                        continue
                    if up in _COL_MODIFIER_STOP_WORDS or up in ("FIRST", "AFTER"):
                        break
            if tok.is_punct("("):
                depth += 1
            elif tok.is_punct(")"):
                depth -= 1
            expr.append(cur.advance())

        if depth != 0:
            raise cur.err("unbalanced parentheses in DEFAULT expression")
        if not expr:
            raise cur.err("missing expression after DEFAULT")
        return expr

    @staticmethod
    def _strip_outer_parens(toks: Sequence[Token]) -> list[Token]:
        res = list(toks)
        while len(res) >= 2 and res[0].is_punct("(") and res[-1].is_punct(")"):
            depth = 0
            wraps_all = True
            for idx, t in enumerate(res):
                if t.is_punct("("):
                    depth += 1
                elif t.is_punct(")"):
                    depth -= 1
                    if depth == 0 and idx < len(res) - 1:
                        wraps_all = False
                        break
            if wraps_all and depth == 0:
                res = res[1:-1]
            else:
                break
        return res

    def _expr_is_null(self, expr_toks: Sequence[Token]) -> bool:
        core = self._strip_outer_parens(expr_toks)
        if not core:
            return True
        # Literal `NULL`
        if len(core) == 1 and core[0].is_word("NULL"):
            return True
        # `NULL::type`
        if len(core) >= 3 and core[0].is_word("NULL") and core[1].is_op("::"):
            return True
        # `CAST(NULL AS ...)`
        if len(core) >= 5 and core[0].is_word("CAST") and core[1].is_punct("(") and core[-1].is_punct(")"):
            inner = self._strip_outer_parens(core[2:-1])
            if inner and inner[0].is_word("NULL") and (len(inner) == 1 or inner[1].is_word("AS")):
                return True
        return False

    def _is_simple_sql_type_tokens(self, toks: Sequence[Token]) -> bool:
        if not toks:
            return False
        tcur = _Cursor(toks, "<default_type>", toks[0].line, _tokens_snippet(toks))
        try:
            self._parse_sql_type(tcur)
            tcur.ensure_end()
            return True
        except SqlExtractError:
            return False

    def _is_constant_literal_default(self, expr_toks: Sequence[Token]) -> bool:
        core = self._strip_outer_parens(expr_toks)
        if not core:
            return False

        # Check for top-level `::type` cast(s) at depth 0
        depth = 0
        first_cast_idx: int | None = None
        for idx, t in enumerate(core):
            if t.is_punct("("):
                depth += 1
            elif t.is_punct(")"):
                depth -= 1
            elif depth == 0 and t.is_op("::"):
                first_cast_idx = idx
                break

        if first_cast_idx is not None:
            if not self._is_constant_literal_default(core[:first_cast_idx]):
                return False
            seg_start = first_cast_idx + 1
            seg_depth = 0
            pos = seg_start
            while pos <= len(core):
                at_end = pos == len(core)
                is_next_cast = (not at_end) and seg_depth == 0 and core[pos].is_op("::")
                if at_end or is_next_cast:
                    if not self._is_simple_sql_type_tokens(core[seg_start:pos]):
                        return False
                    seg_start = pos + 1
                elif core[pos].is_punct("("):
                    seg_depth += 1
                elif core[pos].is_punct(")"):
                    seg_depth -= 1
                pos += 1
            return True

        # `CAST(<literal> AS <type>)`
        if len(core) >= 5 and core[0].is_word("CAST") and core[1].is_punct("(") and core[-1].is_punct(")"):
            inner = core[2:-1]
            depth = 0
            as_indices: list[int] = []
            for idx, t in enumerate(inner):
                if t.is_punct("("):
                    depth += 1
                elif t.is_punct(")"):
                    depth -= 1
                elif depth == 0 and t.is_word("AS"):
                    as_indices.append(idx)
            if len(as_indices) != 1:
                return False
            as_idx = as_indices[0]
            return (
                self._is_constant_literal_default(inner[:as_idx])
                and self._is_simple_sql_type_tokens(inner[as_idx + 1 :])
            )

        # Simple literal: `'...'`, `123`, `+123`, `-123`, `TRUE`, `FALSE`, `NULL`
        if len(core) == 1:
            t0 = core[0]
            if t0.kind in ("STRING", "NUMBER"):
                return True
            if t0.kind == "WORD" and t0.upper in ("TRUE", "FALSE", "NULL"):
                return True
            return False
        if len(core) == 2 and (core[0].is_op("+") or core[0].is_op("-")) and core[1].kind == "NUMBER":
            return True
        return False

    # ---- Constraint Helper Parsers ----

    def _parse_single_or_multi_col_parens(
        self, cur: _Cursor, *, kind: str, allow_multi: bool
    ) -> list[str]:
        lp = cur.expect_punct("(")
        cols: list[str] = []
        while True:
            cname, cline = cur.parse_ident("column")
            # Optional MySQL prefix length `col(191)` or sort order `ASC`/`DESC`
            if cur.peek() is not None and cur.peek().is_punct("("):
                if kind in ("PRIMARY KEY", "FOREIGN KEY", "UNIQUE"):
                    raise cur.err(f"expression or prefix length in {kind} is not supported", line=cline)
                self._skip_balanced_parens(cur)
            cur.match_word("ASC", "DESC")
            cols.append(cname)
            if cur.match_punct(",") is not None:
                continue
            break
        if cur.match_punct(")") is None:
            raise cur.err(f"expected ')' closing {kind} column list", line=lp.line)
        if not allow_multi and len(cols) != 1:
            raise cur.err(f"composite multi-column {kind} ({', '.join(cols)}) is not supported", line=lp.line)
        return cols

    def _parse_references_clause(
        self, cur: _Cursor, *, allow_not_valid: bool
    ) -> tuple[str, str, str | None, str | None, bool]:
        cur.expect_word("REFERENCES")
        pt_key, pt_disp, _ = self._parse_table_ref(cur)
        pc_opt: str | None = None
        if cur.peek() is not None and cur.peek().is_punct("("):
            pcols = self._parse_single_or_multi_col_parens(cur, kind="FOREIGN KEY REFERENCES", allow_multi=False)
            pc_opt = pcols[0]

        on_delete: str | None = None
        not_valid = False

        while not cur.at_end():
            if cur.match_word("MATCH") is not None:
                if cur.match_word("SIMPLE", "FULL", "PARTIAL") is None:
                    raise cur.err("invalid MATCH clause in REFERENCES")
                continue

            if cur.match_word("ON") is not None:
                act_line = cur.cur_line()
                if cur.match_word("DELETE") is not None:
                    mode_str = self._parse_fk_referential_action(cur)
                    on_delete = _normalize_on_delete(
                        mode_str, filename=cur.filename, line=act_line, snippet=cur.snippet
                    )
                elif cur.match_word("UPDATE") is not None:
                    _ = self._parse_fk_referential_action(cur)
                else:
                    # Put `ON` back if it belongs to something else (unlikely inside REFERENCES)
                    cur.pos -= 1
                    break
                continue

            if cur.match_word("DEFERRABLE") is not None:
                if cur.match_word("INITIALLY") is not None:
                    if cur.match_word("DEFERRED", "IMMEDIATE") is None:
                        raise cur.err("expected DEFERRED or IMMEDIATE after INITIALLY")
                continue

            if cur.match_word("NOT") is not None:
                if allow_not_valid and cur.match_word("VALID") is not None:
                    not_valid = True
                    continue
                if cur.match_word("DEFERRABLE") is not None:
                    if cur.match_word("INITIALLY") is not None:
                        cur.match_word("DEFERRED", "IMMEDIATE")
                    continue
                cur.pos -= 1
                break

            break

        return pt_key, pt_disp, pc_opt, on_delete, not_valid

    def _parse_fk_referential_action(self, cur: _Cursor) -> str:
        if cur.match_word("CASCADE") is not None:
            return "cascade"
        if cur.match_word("RESTRICT") is not None:
            return "restrict"
        if cur.match_word("NO") is not None:
            cur.expect_word("ACTION")
            return "no_action"
        if cur.match_word("SET") is not None:
            if cur.match_word("NULL") is not None:
                return "set_null"
            if cur.match_word("DEFAULT") is not None:
                raise cur.err("ON DELETE/UPDATE SET DEFAULT is not supported")
            raise cur.err("expected NULL after ON DELETE/UPDATE SET")
        bad = cur.peek()
        raise cur.err(f"expected referential action (CASCADE, RESTRICT, NO ACTION, SET NULL), got {bad.raw if bad else 'EOF'!r}")

    def _parse_check_is_not_null(
        self,
        cur: _Cursor,
        *,
        tstate: TableState | None = None,
        expected_col: str | None = None,
    ) -> str:
        line = cur.cur_line()
        inner = self._skip_balanced_parens(cur)
        core = self._strip_outer_parens(inner)

        # Must strictly be `[<table_name>.]<col> IS NOT NULL`
        col_tok: Token | None = None
        rest_idx = 0
        if len(core) == 4 and core[0].kind in ("WORD", "QIDENT"):
            col_tok = core[0]
            rest_idx = 1
        elif (
            len(core) == 6
            and core[0].kind in ("WORD", "QIDENT")
            and core[1].is_punct(".")
            and core[2].kind in ("WORD", "QIDENT")
        ):
            qual = core[0].value.lower()
            if tstate is not None and qual != tstate.name.lower():
                raise cur.err(
                    f"CHECK predicate table qualifier {core[0].raw!r} does not match table {tstate.name!r}",
                    line=line,
                )
            col_tok = core[2]
            rest_idx = 3

        if (
            col_tok is None
            or not core[rest_idx].is_word("IS")
            or not core[rest_idx + 1].is_word("NOT")
            or not core[rest_idx + 2].is_word("NULL")
        ):
            raise cur.err(
                "unsupported CHECK predicate; only CHECK (<col> IS NOT NULL) is supported",
                line=line,
            )

        col_norm = col_tok.value.lower() if col_tok.kind == "WORD" else col_tok.value
        _validate_sqlm_ident(col_norm, kind="column", filename=cur.filename, line=line, snippet=cur.snippet)

        if expected_col is not None and col_norm.lower() != expected_col.lower():
            raise cur.err(
                f"column CHECK ({col_norm} IS NOT NULL) does not match column {expected_col!r}",
                line=line,
            )
        if tstate is not None:
            cdef = self._require_live_col(tstate, col_norm, cur, line=line)
            return cdef.name
        return col_norm

    # ---- ALTER TABLE ----

    def _parse_alter(self, cur: _Cursor, *, tx: _TxState) -> None:
        cur.expect_word("ALTER")
        if cur.match_word("TABLE") is None:
            nxt = cur.peek()
            raise cur.err(f"unsupported ALTER {nxt.raw.upper() if nxt else ''} statement")

        self.migration_started = True

        if cur.match_word("IF") is not None:
            cur.expect_word("EXISTS")
        cur.match_word("ONLY")

        tkey, tdisp, tline = self._parse_table_ref(cur)
        tstate = self._require_table(tkey, tdisp, cur, line=tline)

        remaining = cur.tokens[cur.pos :]
        if not remaining:
            raise cur.err(f"empty ALTER TABLE statement on {tstate.name!r}")

        raw_chunks = self._split_alter_chunks(remaining, cur)
        action_chunks, algo_mode, lock_mode = self._extract_alter_algo_lock(raw_chunks, cur)
        if self.dialect == "mysql" and (algo_mode == "COPY" or lock_mode in ("SHARED", "EXCLUSIVE")):
            raise cur.err(
                f"blocking MySQL ALTER TABLE option ALGORITHM={algo_mode or 'DEFAULT'}, LOCK={lock_mode or 'DEFAULT'} acquires a table copy or read/write lock",
                line=cur.stmt_line,
            )
        has_lock_none = self._compute_lock_none(algo_mode, lock_mode)

        if not action_chunks:
            # Pure `ALTER TABLE t ALGORITHM=..., LOCK=...;` with no schema action -> fail-closed
            raise cur.err("ALTER TABLE has no column or constraint actions")

        stmt_has_not_valid = False
        stmt_has_validate = False
        stmt_has_non_validate_alter = False
        validate_line: int | None = None

        for chunk in action_chunks:
            ac = _Cursor(chunk, cur.filename, chunk[0].line, _tokens_snippet(chunk))
            is_validate, added_not_valid = self._lower_alter_action(ac, tstate, has_lock_none=has_lock_none)
            ac.ensure_end()
            if is_validate:
                stmt_has_validate = True
                if validate_line is None:
                    validate_line = chunk[0].line
            else:
                stmt_has_non_validate_alter = True
            if added_not_valid:
                stmt_has_not_valid = True

        if stmt_has_validate and stmt_has_not_valid:
            raise cur.err(
                "cannot combine ADD CONSTRAINT ... NOT VALID and VALIDATE CONSTRAINT in the same ALTER TABLE statement",
                line=validate_line,
            )
        if self.dialect == "postgres" and stmt_has_validate and stmt_has_non_validate_alter:
            raise cur.err(
                "cannot combine ACCESS EXCLUSIVE ALTER TABLE action with VALIDATE CONSTRAINT in the same statement",
                line=validate_line,
            )
        if self.dialect == "postgres" and tx.active:
            if stmt_has_validate and (tx.has_not_valid or tx.has_access_exclusive_alter):
                raise cur.err(
                    "VALIDATE CONSTRAINT cannot run in the same PostgreSQL transaction as an ACCESS EXCLUSIVE or NOT VALID ALTER TABLE action",
                    line=validate_line,
                )
            if stmt_has_non_validate_alter and tx.has_update:
                raise cur.err(
                    "ACCESS EXCLUSIVE ALTER TABLE action cannot run in the same PostgreSQL transaction after UPDATE backfill",
                    line=cur.stmt_line,
                )
            if stmt_has_not_valid:
                tx.has_not_valid = True
            if stmt_has_non_validate_alter:
                tx.has_access_exclusive_alter = True

    def _split_alter_chunks(self, tokens: Sequence[Token], cur: _Cursor) -> list[list[Token]]:
        chunks: list[list[Token]] = []
        buf: list[Token] = []
        depth = 0
        for tok in tokens:
            if tok.is_punct("("):
                depth += 1
                buf.append(tok)
            elif tok.is_punct(")"):
                depth -= 1
                if depth < 0:
                    raise cur.err("unmatched ')' in ALTER TABLE", line=tok.line)
                buf.append(tok)
            elif tok.is_punct(",") and depth == 0:
                if not buf:
                    raise cur.err("empty action before ',' in ALTER TABLE", line=tok.line)
                chunks.append(buf)
                buf = []
            else:
                buf.append(tok)
        if depth != 0:
            raise cur.err("unclosed '(' in ALTER TABLE")
        if not buf:
            raise cur.err("trailing ',' in ALTER TABLE")
        chunks.append(buf)
        return chunks

    def _extract_alter_algo_lock(
        self, chunks: Sequence[list[Token]], cur: _Cursor
    ) -> tuple[list[list[Token]], str | None, str | None]:
        algo_mode: str | None = None
        lock_mode: str | None = None
        cleaned_chunks: list[list[Token]] = []

        def _record_opt(opt_kind: str, val: str, opt_line: int) -> None:
            nonlocal algo_mode, lock_mode
            if opt_kind == "ALGORITHM":
                if algo_mode is not None:
                    raise cur.err("duplicate ALGORITHM/LOCK option in statement", line=opt_line)
                algo_mode = val
            else:
                if lock_mode is not None:
                    raise cur.err("duplicate ALGORITHM/LOCK option in statement", line=opt_line)
                lock_mode = val

        for chunk in chunks:
            # A chunk might be pure `ALGORITHM [=] ...` / `LOCK [=] ...` (possibly space-chained),
            # OR an action with trailing space-separated `ALGORITHM [=] ...` / `LOCK [=] ...`!
            rem = list(chunk)
            # First strip leading pure ALGORITHM / LOCK clauses if the whole chunk is just options
            while rem and rem[0].kind == "WORD" and rem[0].upper in ("ALGORITHM", "LOCK"):
                opt_tok = rem[0]
                val, consumed = self._parse_algo_or_lock_tokens(rem, 0, cur)
                _record_opt(opt_tok.upper, val, opt_tok.line)
                rem = rem[consumed:]

            if not rem:
                continue

            # Also check trailing `ALGORITHM [=] <val>` / `LOCK [=] <val>` at paren-depth 0 at end of `rem`
            while len(rem) >= 2:
                # Could end with `<OPT> <VAL>` (2 tokens) or `<OPT> = <VAL>` (3 tokens)
                if len(rem) >= 3 and rem[-3].kind == "WORD" and rem[-3].upper in ("ALGORITHM", "LOCK") and rem[-2].is_op("="):
                    opt_tok = rem[-3]
                    val, consumed = self._parse_algo_or_lock_tokens(rem, len(rem) - 3, cur)
                    assert consumed == 3
                    _record_opt(opt_tok.upper, val, opt_tok.line)
                    rem = rem[:-3]
                    continue
                if (
                    len(rem) >= 4
                    and rem[-2].kind == "WORD"
                    and rem[-2].upper in ("ALGORITHM", "LOCK")
                    and rem[-1].kind == "WORD"
                    and rem[-3].upper not in ("CONSTRAINT", "COLUMN", "ADD", "DROP", "RENAME", "ALTER", "MODIFY", "CHANGE", "TO")
                ):
                    opt_tok = rem[-2]
                    val, consumed = self._parse_algo_or_lock_tokens(rem, len(rem) - 2, cur)
                    assert consumed == 2
                    _record_opt(opt_tok.upper, val, opt_tok.line)
                    rem = rem[:-2]
                    continue
                break

            if rem:
                cleaned_chunks.append(rem)

        return cleaned_chunks, algo_mode, lock_mode

    def _parse_algo_or_lock_tokens(
        self, toks: Sequence[Token], idx: int, cur: _Cursor
    ) -> tuple[str, int]:
        kw_tok = toks[idx]
        kind = kw_tok.upper
        j = idx + 1
        if j < len(toks) and toks[j].is_op("="):
            j += 1
        if j >= len(toks) or toks[j].kind not in ("WORD", "QIDENT"):
            raise cur.err(f"expected mode value after {kind}", line=kw_tok.line)
        val = toks[j].value.upper()
        if kind == "ALGORITHM":
            if val not in ("DEFAULT", "INPLACE", "INSTANT", "COPY"):
                raise cur.err(f"unsupported MySQL ALGORITHM={toks[j].raw!r}", line=toks[j].line)
        else:
            if val not in ("DEFAULT", "NONE", "SHARED", "EXCLUSIVE"):
                raise cur.err(f"unsupported MySQL LOCK={toks[j].raw!r}", line=toks[j].line)
        return val, (j + 1 - idx)

    @staticmethod
    def _compute_lock_none(algo_mode: str | None, lock_mode: str | None) -> bool:
        if algo_mode == "COPY" or lock_mode in ("SHARED", "EXCLUSIVE"):
            return False
        if lock_mode == "NONE":
            return True
        if algo_mode == "INSTANT" and lock_mode is None:
            return True
        return False

    def _lower_alter_action(self, cur: _Cursor, tstate: TableState, *, has_lock_none: bool) -> tuple[bool, bool]:
        """Lower one ALTER TABLE action; returns `(is_validate, added_not_valid)`."""
        lead = cur.peek()
        assert lead is not None
        kw = lead.upper

        if kw == "ADD":
            added_not_valid = self._lower_alter_add(cur, tstate, has_lock_none=has_lock_none)
            return False, added_not_valid

        if kw == "DROP":
            self._lower_alter_drop(cur, tstate)
            return False, False

        if kw == "RENAME":
            self._lower_alter_rename(cur, tstate)
            return False, False

        if kw == "ALTER":
            self._lower_alter_column(cur, tstate, has_lock_none=has_lock_none)
            return False, False

        if kw == "MODIFY":
            self._lower_alter_modify(cur, tstate, has_lock_none=has_lock_none)
            return False, False

        if kw == "CHANGE":
            self._lower_alter_change(cur, tstate, has_lock_none=has_lock_none)
            return False, False

        if kw == "VALIDATE":
            self._lower_alter_validate(cur, tstate)
            return True, False

        raise cur.err(f"unsupported ALTER TABLE action starting with {lead.raw!r}", line=lead.line)

    def _lower_alter_add(self, cur: _Cursor, tstate: TableState, *, has_lock_none: bool) -> bool:
        add_tok = cur.expect_word("ADD")
        nxt = cur.peek()
        if nxt is None:
            raise cur.err("incomplete ALTER TABLE ADD action", line=add_tok.line)

        # Table-level constraints / MySQL ADD [UNIQUE] INDEX|KEY
        if nxt.upper in ("CONSTRAINT", "CHECK", "FOREIGN", "UNIQUE", "PRIMARY", "INDEX", "KEY"):
            return self._lower_alter_add_constraint_or_index(cur, tstate, has_lock_none=has_lock_none)

        # Column addition: `ADD [COLUMN] [IF NOT EXISTS] c <type> ...`
        cur.match_word("COLUMN")
        if cur.match_word("IF") is not None:
            cur.expect_word("NOT")
            cur.expect_word("EXISTS")

        parsed = self._parse_column_def(cur, allow_pk=False, allow_fk=True, in_alter=True)
        ckey = parsed.name.lower()
        if ckey in tstate.live_cols:
            raise cur.err(f"column {parsed.name!r} already exists on table {tstate.name!r}", line=parsed.line)

        parts = [f"add_column {tstate.name}.{parsed.name}"]
        parts.append("not_null" if parsed.not_null else "nullable")
        if parsed.has_default:
            parts.append("default")
        if parsed.unique:
            parts.append("unique")
        self.mig_steps.append(" ".join(parts))

        tstate.known_col_names[ckey] = parsed.name
        tstate.live_cols[ckey] = ColDef(
            name=parsed.name,
            pk=False,
            not_null=parsed.not_null,
            has_default=parsed.has_default,
            unique=parsed.unique,
            soft_delete=(ckey == "deleted_at"),
            sql_type=parsed.sql_type,
        )
        for con_name, con_kind in parsed.named_constraints:
            self._record_constraint(tstate, con_name, con_kind, parsed.name, valid=True, cur=cur, line=parsed.line)

        if parsed.inline_fk is not None:
            if self.dialect == "mysql" and has_lock_none:
                raise cur.err(
                    "MySQL ADD FOREIGN KEY is incompatible with LOCK=NONE while foreign_key_checks=1",
                    line=parsed.line,
                )
            pt_key, pt_disp, pc_opt, on_del, fk_cname = parsed.inline_fk
            pt_state = self._require_table(pt_key, pt_disp, cur, line=parsed.line)
            pc_def = self._resolve_parent_fk_col(pt_state, pc_opt, cur, line=parsed.line)
            if (tstate.name.lower(), ckey) == (pt_state.name.lower(), pc_def.name.lower()):
                raise cur.err(
                    f"self-column foreign key {tstate.name}.{parsed.name} -> {pt_state.name}.{pc_def.name} is invalid",
                    line=parsed.line,
                )
            tstate.live_fks[ckey] = FkDef(
                col=parsed.name,
                parent_table=pt_state.name,
                parent_col=pc_def.name,
                on_delete=on_del,
            )
            if fk_cname is not None:
                self._record_constraint(tstate, fk_cname, "fk", parsed.name, valid=True, cur=cur, line=parsed.line)
            fk_parts = [f"add_fk {tstate.name}.{parsed.name} -> {pt_state.name}.{pc_def.name}"]
            if on_del is not None:
                fk_parts.append(f"on_delete {on_del}")
            if has_lock_none:
                fk_parts.append("lock_none")
            self.mig_steps.append(" ".join(fk_parts))
        return False

    def _lower_alter_add_constraint_or_index(
        self, cur: _Cursor, tstate: TableState, *, has_lock_none: bool
    ) -> bool:
        line = cur.cur_line()
        cname: str | None = None
        if cur.match_word("CONSTRAINT") is not None:
            cname, _ = cur.parse_raw_ident("constraint name")

        if cur.match_word("PRIMARY") is not None:
            raise cur.err("ALTER TABLE ... ADD PRIMARY KEY cannot be lowered", line=line)

        if cur.match_word("CHECK") is not None:
            if self.dialect == "mysql":
                raise cur.err("MySQL ADD CHECK evaluates rows across the table", line=line)
            chk_col = self._parse_check_is_not_null(cur, tstate=tstate)
            not_valid = False
            if cur.match_word("NOT") is not None:
                if cur.match_word("VALID") is not None:
                    not_valid = True
                elif cur.match_word("ENFORCED") is not None:
                    raise cur.err("CHECK ... NOT ENFORCED is not supported", line=line)
                else:
                    raise cur.err("expected VALID after CHECK (...) NOT", line=line)
            step = f"add_check_not_null {tstate.name}.{chk_col}"
            if not_valid:
                step += " not_valid"
            self.mig_steps.append(step)
            if cname is not None:
                self._record_constraint(
                    tstate, cname, "check_nn", chk_col, valid=not not_valid, cur=cur, line=line
                )
            return not_valid

        if cur.match_word("FOREIGN") is not None:
            cur.expect_word("KEY")
            if cur.peek() is not None and not cur.peek().is_punct("("):
                cur.parse_raw_ident("foreign key index name")
            cols = self._parse_single_or_multi_col_parens(cur, kind="FOREIGN KEY", allow_multi=False)
            cdef = self._require_live_col(tstate, cols[0], cur, line=line)
            if cdef.name.lower() in tstate.live_fks:
                raise cur.err(f"column {tstate.name}.{cdef.name} already has an active foreign key", line=line)

            pt_key, pt_disp, pc_opt, on_del, not_valid = self._parse_references_clause(cur, allow_not_valid=True)
            if self.dialect == "mysql" and not_valid:
                raise cur.err("NOT VALID foreign key constraint is PostgreSQL-only", line=line)
            if self.dialect == "mysql" and has_lock_none:
                raise cur.err(
                    "MySQL ADD FOREIGN KEY is incompatible with LOCK=NONE while foreign_key_checks=1",
                    line=line,
                )
            pt_state = self._require_table(pt_key, pt_disp, cur, line=line)
            pc_def = self._resolve_parent_fk_col(pt_state, pc_opt, cur, line=line)
            if (tstate.name.lower(), cdef.name.lower()) == (pt_state.name.lower(), pc_def.name.lower()):
                raise cur.err(
                    f"self-column foreign key {tstate.name}.{cdef.name} -> {pt_state.name}.{pc_def.name} is invalid",
                    line=line,
                )

            tstate.live_fks[cdef.name.lower()] = FkDef(
                col=cdef.name,
                parent_table=pt_state.name,
                parent_col=pc_def.name,
                on_delete=on_del,
            )
            if cname is not None:
                self._record_constraint(
                    tstate, cname, "fk", cdef.name, valid=not not_valid, cur=cur, line=line
                )

            fk_parts = [f"add_fk {tstate.name}.{cdef.name} -> {pt_state.name}.{pc_def.name}"]
            if on_del is not None:
                fk_parts.append(f"on_delete {on_del}")
            if not_valid:
                fk_parts.append("not_valid")
            if has_lock_none:
                fk_parts.append("lock_none")
            self.mig_steps.append(" ".join(fk_parts))
            return not_valid

        if cur.match_word("UNIQUE") is not None:
            cur.match_word("INDEX", "KEY")
            if cur.match_word("USING") is not None:
                raise cur.err("ADD CONSTRAINT ... UNIQUE USING INDEX is not supported", line=line)
            idx_name: str | None = None
            if cur.peek() is not None and not cur.peek().is_punct("("):
                idx_name, _ = cur.parse_raw_ident("unique index name")
            cols = self._parse_single_or_multi_col_parens(cur, kind="UNIQUE", allow_multi=False)
            if cur.match_word("USING") is not None:
                cur.parse_raw_ident("index method")
            cdef = self._require_live_col(tstate, cols[0], cur, line=line)
            cdef.unique = True
            eff_name = cname or idx_name
            if eff_name is not None:
                self._record_constraint(tstate, eff_name, "unique", cdef.name, valid=True, cur=cur, line=line)
            step = f"create_index {tstate.name}.{cdef.name} unique"
            if has_lock_none:
                step += " lock_none"
            self.mig_steps.append(step)
            return False

        if cname is None and cur.match_word("INDEX", "KEY") is not None:
            if cur.peek() is not None and not cur.peek().is_punct("("):
                cur.parse_raw_ident("index name")
            if cur.match_word("USING") is not None:
                cur.parse_raw_ident("index method")
            cols = self._parse_single_or_multi_col_parens(cur, kind="INDEX", allow_multi=True)
            resolved = [self._require_live_col(tstate, c, cur, line=line) for c in cols]
            if cur.match_word("USING") is not None:
                cur.parse_raw_ident("index method")
            step = f"create_index {tstate.name}.{resolved[0].name}"
            if has_lock_none:
                step += " lock_none"
            self.mig_steps.append(step)
            return False

        bad = cur.peek()
        raise cur.err(f"unsupported ALTER TABLE ADD {bad.raw if bad else ''!r}", line=line)

    def _lower_alter_drop(self, cur: _Cursor, tstate: TableState) -> None:
        line = cur.cur_line()
        cur.expect_word("DROP")

        if cur.match_word("CONSTRAINT") is not None:
            if cur.match_word("IF") is not None:
                cur.expect_word("EXISTS")
            cname, cline = cur.parse_raw_ident("constraint name")
            if cur.match_word("CASCADE") is not None:
                raise cur.err(f"DROP CONSTRAINT {cname!r} CASCADE is unsafe and not supported", line=cline)
            cur.match_word("RESTRICT")
            info = tstate.live_constraints.get(cname.lower())
            if info is None:
                raise cur.err(f"DROP CONSTRAINT references unknown constraint {cname!r} on table {tstate.name!r}", line=cline)
            if info.kind == "fk":
                self.mig_steps.append(f"drop_fk {tstate.name}.{info.col}")
                tstate.live_fks.pop(info.col.lower(), None)
                tstate.live_constraints.pop(cname.lower(), None)
            elif info.kind == "check_nn":
                self.mig_steps.append(f"drop_not_null {tstate.name}.{info.col}")
                cdef_nn = tstate.live_cols.get(info.col.lower())
                if cdef_nn is not None and not cdef_nn.pk:
                    cdef_nn.not_null = False
                tstate.live_constraints.pop(cname.lower(), None)
            else:
                raise cur.err(
                    f"DROP CONSTRAINT on {info.kind} constraint {cname!r} cannot be lowered",
                    line=cline,
                )
            return

        if cur.match_word("FOREIGN") is not None:
            cur.expect_word("KEY")
            cname, cline = cur.parse_raw_ident("foreign key constraint name")
            info = tstate.live_constraints.get(cname.lower())
            if info is None or info.kind != "fk":
                raise cur.err(
                    f"DROP FOREIGN KEY references unknown FK constraint {cname!r} on table {tstate.name!r}",
                    line=cline,
                )
            self.mig_steps.append(f"drop_fk {tstate.name}.{info.col}")
            tstate.live_fks.pop(info.col.lower(), None)
            tstate.live_constraints.pop(cname.lower(), None)
            return

        if cur.match_word("INDEX", "KEY", "PRIMARY", "CHECK") is not None:
            raise cur.err("ALTER TABLE DROP INDEX / KEY / PRIMARY KEY / CHECK is not supported", line=line)

        cur.match_word("COLUMN")
        if cur.match_word("IF") is not None:
            cur.expect_word("EXISTS")
        cname, cline = cur.parse_ident("column")
        if cur.match_word("CASCADE") is not None:
            raise cur.err(f"DROP COLUMN {tstate.name}.{cname} CASCADE is unsafe and not supported", line=cline)
        cur.match_word("RESTRICT")

        cdef = self._require_live_col(tstate, cname, cur, line=cline)
        ckey = cdef.name.lower()
        self.mig_steps.append(f"drop_column {tstate.name}.{cdef.name}")
        tstate.live_cols.pop(ckey, None)
        tstate.live_fks.pop(ckey, None)
        for k, v in list(tstate.live_constraints.items()):
            if v.col.lower() == ckey:
                tstate.live_constraints.pop(k, None)

    def _lower_alter_rename(self, cur: _Cursor, tstate: TableState) -> None:
        line = cur.cur_line()
        cur.expect_word("RENAME")
        if cur.match_word("TO") is not None:
            raise cur.err("ALTER TABLE ... RENAME TO (table rename) is not supported", line=line)
        if cur.match_word("CONSTRAINT", "INDEX", "KEY") is not None:
            raise cur.err("ALTER TABLE RENAME CONSTRAINT/INDEX is not supported", line=line)
        cur.match_word("COLUMN")
        old_c, old_line = cur.parse_ident("column")
        cur.expect_word("TO")
        new_c, new_line = cur.parse_ident("column")

        old_def = self._require_live_col(tstate, old_c, cur, line=old_line)
        if new_c.lower() in tstate.live_cols:
            raise cur.err(f"cannot rename {old_def.name!r} to existing column {new_c!r} on table {tstate.name!r}", line=new_line)

        old_key = old_def.name.lower()
        new_key = new_c.lower()
        self.mig_steps.append(f"rename_column {tstate.name}.{old_def.name} -> {new_c}")

        tstate.live_cols.pop(old_key)
        old_def.name = new_c
        tstate.live_cols[new_key] = old_def
        tstate.known_col_names[new_key] = new_c

        if old_key in tstate.live_fks:
            fk = tstate.live_fks.pop(old_key)
            fk.col = new_c
            tstate.live_fks[new_key] = fk
        for info in tstate.live_constraints.values():
            if info.col.lower() == old_key:
                info.col = new_c

    def _lower_alter_column(self, cur: _Cursor, tstate: TableState, *, has_lock_none: bool) -> None:
        cur.expect_word("ALTER")
        cur.match_word("COLUMN")
        cname, cline = cur.parse_ident("column")
        cdef = self._require_live_col(tstate, cname, cur, line=cline)

        if cur.match_word("SET") is not None:
            if cur.match_word("NOT") is not None:
                cur.expect_word("NULL")
                step = f"set_not_null {tstate.name}.{cdef.name}"
                if has_lock_none:
                    step += " lock_none"
                self.mig_steps.append(step)
                cdef.not_null = True
                return

            if cur.match_word("DEFAULT") is not None:
                expr_toks = self._parse_default_expr(cur)
                if not self._is_constant_literal_default(expr_toks):
                    raise cur.err(
                        "non-constant/potentially volatile DEFAULT expression in ALTER TABLE may rewrite table under lock",
                        line=cline,
                    )
                if self._expr_is_null(expr_toks):
                    if cdef.not_null:
                        raise cur.err(f"cannot SET DEFAULT NULL on NOT NULL column {tstate.name}.{cdef.name}", line=cline)
                    self.mig_steps.append(f"drop_default {tstate.name}.{cdef.name}")
                    cdef.has_default = False
                else:
                    self.mig_steps.append(f"set_default {tstate.name}.{cdef.name}")
                    cdef.has_default = True
                return

            if cur.match_word("DATA") is not None:
                cur.expect_word("TYPE")
                raise cur.err(f"ALTER COLUMN {tstate.name}.{cdef.name} SET DATA TYPE is not supported", line=cline)

            bad = cur.peek()
            raise cur.err(f"unsupported ALTER COLUMN {cdef.name} SET {bad.raw if bad else ''!r}", line=cline)

        if cur.match_word("DROP") is not None:
            if cur.match_word("NOT") is not None:
                cur.expect_word("NULL")
                if cdef.pk:
                    raise cur.err(f"cannot DROP NOT NULL on PRIMARY KEY column {tstate.name}.{cdef.name}", line=cline)
                self.mig_steps.append(f"drop_not_null {tstate.name}.{cdef.name}")
                cdef.not_null = False
                return

            if cur.match_word("DEFAULT") is not None:
                self.mig_steps.append(f"drop_default {tstate.name}.{cdef.name}")
                cdef.has_default = False
                return

            bad = cur.peek()
            raise cur.err(f"unsupported ALTER COLUMN {cdef.name} DROP {bad.raw if bad else ''!r}", line=cline)

        if cur.match_word("TYPE") is not None:
            raise cur.err(f"ALTER COLUMN {tstate.name}.{cdef.name} TYPE change is not supported", line=cline)

        bad = cur.peek()
        raise cur.err(f"unsupported ALTER COLUMN clause {bad.raw if bad else ''!r}", line=cline)

    def _lower_alter_modify(self, cur: _Cursor, tstate: TableState, *, has_lock_none: bool) -> None:
        cur.expect_word("MODIFY")
        cur.match_word("COLUMN")
        parsed = self._parse_column_def(cur, allow_pk=False, allow_fk=False, in_alter=True)
        cdef = self._require_live_col(tstate, parsed.name, cur, line=parsed.line)
        self._apply_mysql_col_redefinition(cur, tstate, cdef, parsed, has_lock_none=has_lock_none, is_rename=False)

    def _lower_alter_change(self, cur: _Cursor, tstate: TableState, *, has_lock_none: bool) -> None:
        cur.expect_word("CHANGE")
        cur.match_word("COLUMN")
        old_c, old_line = cur.parse_ident("column")
        old_def = self._require_live_col(tstate, old_c, cur, line=old_line)
        parsed = self._parse_column_def(cur, allow_pk=False, allow_fk=False, in_alter=True)

        did_rename = old_def.name.lower() != parsed.name.lower()
        if did_rename:
            if parsed.name.lower() in tstate.live_cols:
                raise cur.err(
                    f"cannot CHANGE {old_def.name!r} to existing column {parsed.name!r} on table {tstate.name!r}",
                    line=parsed.line,
                )
            old_key = old_def.name.lower()
            new_key = parsed.name.lower()
            self.mig_steps.append(f"rename_column {tstate.name}.{old_def.name} -> {parsed.name}")
            tstate.live_cols.pop(old_key)
            old_def.name = parsed.name
            tstate.live_cols[new_key] = old_def
            tstate.known_col_names[new_key] = parsed.name
            if old_key in tstate.live_fks:
                fk = tstate.live_fks.pop(old_key)
                fk.col = parsed.name
                tstate.live_fks[new_key] = fk
            for info in tstate.live_constraints.values():
                if info.col.lower() == old_key:
                    info.col = parsed.name

        self._apply_mysql_col_redefinition(
            cur, tstate, old_def, parsed, has_lock_none=has_lock_none, is_rename=did_rename
        )

    def _apply_mysql_col_redefinition(
        self,
        cur: _Cursor,
        tstate: TableState,
        cdef: ColDef,
        parsed: _ParsedColDef,
        *,
        has_lock_none: bool,
        is_rename: bool,
    ) -> None:
        if cdef.sql_type is None:
            raise cur.err(
                f"MODIFY/CHANGE COLUMN on {tstate.name}.{cdef.name} cannot verify data-type preservation because baseline column type is unknown",
                line=parsed.line,
            )
        if cdef.sql_type != parsed.sql_type:
            raise cur.err(
                f"MODIFY/CHANGE COLUMN on {tstate.name}.{cdef.name} performs a data-type change ({cdef.sql_type!r} -> {parsed.sql_type!r})",
                line=parsed.line,
            )
        if cdef.pk and not parsed.not_null:
            raise cur.err(f"cannot make PRIMARY KEY column {tstate.name}.{cdef.name} nullable", line=parsed.line)

        emitted = 0

        # 1. Default change (emit set_default BEFORE set_not_null so concurrent writers see default)
        if parsed.has_default and (not cdef.has_default or parsed.had_explicit_default):
            if not cdef.has_default:
                self.mig_steps.append(f"set_default {tstate.name}.{cdef.name}")
                cdef.has_default = True
                emitted += 1
            elif not is_rename and not parsed.had_explicit_nullability and not parsed.had_explicit_unique:
                self.mig_steps.append(f"set_default {tstate.name}.{cdef.name}")
                emitted += 1
        elif not parsed.has_default and cdef.has_default:
            self.mig_steps.append(f"drop_default {tstate.name}.{cdef.name}")
            cdef.has_default = False
            emitted += 1

        # 2. Nullability change
        if parsed.not_null:
            if not cdef.not_null or (not is_rename and parsed.had_explicit_nullability and emitted == 0):
                step = f"set_not_null {tstate.name}.{cdef.name}"
                if has_lock_none:
                    step += " lock_none"
                self.mig_steps.append(step)
                cdef.not_null = True
                emitted += 1
        else:
            if cdef.not_null:
                self.mig_steps.append(f"drop_not_null {tstate.name}.{cdef.name}")
                cdef.not_null = False
                emitted += 1
            elif not is_rename and parsed.explicit_null and emitted == 0:
                self.mig_steps.append(f"drop_not_null {tstate.name}.{cdef.name}")
                emitted += 1

        # 3. Uniqueness addition
        if parsed.unique and (not cdef.unique or (not is_rename and parsed.had_explicit_unique and emitted == 0)):
            step = f"create_index {tstate.name}.{cdef.name} unique"
            if has_lock_none:
                step += " lock_none"
            self.mig_steps.append(step)
            cdef.unique = True
            emitted += 1

        if not is_rename and emitted == 0:
            raise cur.err(
                f"MODIFY/CHANGE COLUMN on {tstate.name}.{cdef.name} performs an unmodeled data-type change",
                line=parsed.line,
            )

    def _lower_alter_validate(self, cur: _Cursor, tstate: TableState) -> None:
        cur.expect_word("VALIDATE")
        cur.expect_word("CONSTRAINT")
        cname, cline = cur.parse_raw_ident("constraint name")
        info = tstate.live_constraints.get(cname.lower())
        if info is None:
            raise cur.err(
                f"VALIDATE CONSTRAINT references unknown constraint {cname!r} on table {tstate.name!r}",
                line=cline,
            )
        if info.kind == "check_nn":
            self.mig_steps.append(f"validate_check {tstate.name}.{info.col}")
            info.valid = True
        elif info.kind == "fk":
            self.mig_steps.append(f"validate_fk {tstate.name}.{info.col}")
            info.valid = True
        else:
            raise cur.err(
                f"VALIDATE CONSTRAINT is not supported for {info.kind} constraint {cname!r}",
                line=cline,
            )

    # ---- CREATE [UNIQUE] INDEX ----

    def _parse_create_index(self, cur: _Cursor, *, tx: _TxState) -> None:
        line = cur.cur_line()
        is_unique = cur.match_word("UNIQUE") is not None
        cur.expect_word("INDEX")

        is_concurrently = cur.match_word("CONCURRENTLY") is not None
        if is_concurrently and self.dialect == "mysql":
            raise cur.err("CREATE INDEX CONCURRENTLY is only supported in PostgreSQL", line=line)
        if is_concurrently and tx.active:
            raise cur.err("CREATE INDEX CONCURRENTLY cannot run inside a transaction block", line=line)
        if self.dialect == "postgres" and tx.active and (tx.has_not_valid or tx.has_access_exclusive_alter):
            raise cur.err(
                "CREATE INDEX cannot run in the same PostgreSQL transaction as an ACCESS EXCLUSIVE or NOT VALID ALTER TABLE action",
                line=line,
            )

        if cur.match_word("IF") is not None:
            cur.expect_word("NOT")
            cur.expect_word("EXISTS")

        # Index name (required in MySQL; optional before `ON` in Postgres)
        nxt = cur.peek()
        if nxt is not None and not nxt.is_word("ON"):
            cur.parse_raw_ident("index name")
        elif self.dialect == "mysql":
            raise cur.err("missing index name in MySQL CREATE INDEX", line=line)

        cur.expect_word("ON")
        cur.match_word("ONLY")

        tkey, tdisp, tline = self._parse_table_ref(cur)
        tstate = self._require_table(tkey, tdisp, cur, line=tline)

        if cur.match_word("USING") is not None:
            cur.parse_raw_ident("index method")

        # Parse index column list `(<key1>, <key2>, ...)`
        key_cols = self._parse_index_key_columns(cur, tstate)

        if is_unique and len(key_cols) > 1:
            raise cur.err(
                f"composite CREATE UNIQUE INDEX on {tstate.name}({', '.join(c.name for c in key_cols)}) cannot be lowered to single-column unique",
                line=line,
            )

        has_where = False
        algo_mode: str | None = None
        lock_mode: str | None = None

        while not cur.at_end():
            if cur.match_word("INCLUDE") is not None:
                inc_cols = self._parse_single_or_multi_col_parens(cur, kind="INCLUDE", allow_multi=True)
                for ic_name in inc_cols:
                    self._require_live_col(tstate, ic_name, cur)
                continue
            if cur.match_word("WITH") is not None:
                self._skip_balanced_parens(cur)
                continue
            if cur.match_word("TABLESPACE") is not None:
                cur.parse_raw_ident("tablespace")
                continue
            if cur.match_word("USING") is not None:
                cur.parse_raw_ident("index method")
                continue
            algo_tok = cur.match_word("ALGORITHM")
            if algo_tok is not None:
                if algo_mode is not None:
                    raise cur.err("duplicate ALGORITHM/LOCK option in statement", line=algo_tok.line)
                cur.match_op("=")
                vt = cur.peek()
                if vt is None or vt.kind not in ("WORD", "QIDENT"):
                    raise cur.err("expected value after ALGORITHM")
                cur.advance()
                val = vt.value.upper()
                if val not in ("DEFAULT", "INPLACE", "INSTANT", "COPY"):
                    raise cur.err(f"unsupported index ALGORITHM={vt.raw!r}", line=vt.line)
                algo_mode = val
                continue
            lock_tok = cur.match_word("LOCK")
            if lock_tok is not None:
                if lock_mode is not None:
                    raise cur.err("duplicate ALGORITHM/LOCK option in statement", line=lock_tok.line)
                cur.match_op("=")
                vt = cur.peek()
                if vt is None or vt.kind not in ("WORD", "QIDENT"):
                    raise cur.err("expected value after LOCK")
                cur.advance()
                val = vt.value.upper()
                if val not in ("DEFAULT", "NONE", "SHARED", "EXCLUSIVE"):
                    raise cur.err(f"unsupported index LOCK={vt.raw!r}", line=vt.line)
                lock_mode = val
                continue
            if cur.match_word("WHERE") is not None:
                has_where = True
                # Consume predicate tokens up to optional trailing ALGORITHM / LOCK or end
                where_toks: list[Token] = []
                wdepth = 0
                while not cur.at_end():
                    wt = cur.peek()
                    assert wt is not None
                    if wdepth == 0 and wt.upper in ("ALGORITHM", "LOCK"):
                        break
                    if wt.is_punct("("):
                        wdepth += 1
                    elif wt.is_punct(")"):
                        wdepth -= 1
                        if wdepth < 0:
                            raise cur.err("unmatched ')' in CREATE INDEX WHERE predicate", line=wt.line)
                    where_toks.append(cur.advance())
                if wdepth != 0 or not where_toks:
                    raise cur.err("invalid WHERE predicate in CREATE INDEX", line=line)
                continue

            bad = cur.peek()
            assert bad is not None
            raise cur.err(f"unsupported CREATE INDEX clause {bad.raw!r}", line=bad.line)

        if is_unique and has_where:
            raise cur.err(
                "partial CREATE UNIQUE INDEX ... WHERE ... cannot be lowered without over-claiming full-column uniqueness",
                line=line,
            )

        self.migration_started = True
        target_col = key_cols[0]
        if is_unique:
            target_col.unique = True

        has_lock_none = self._compute_lock_none(algo_mode, lock_mode)
        parts = [f"create_index {tstate.name}.{target_col.name}"]
        if is_unique:
            parts.append("unique")
        if is_concurrently:
            parts.append("concurrently")
        if has_lock_none:
            parts.append("lock_none")
        self.mig_steps.append(" ".join(parts))

    def _parse_index_key_columns(self, cur: _Cursor, tstate: TableState) -> list[ColDef]:
        lp = cur.expect_punct("(")
        cols: list[ColDef] = []
        while True:
            nxt = cur.peek()
            if nxt is None or nxt.is_punct("("):
                raise cur.err("expression index keys are not supported in CREATE INDEX", line=cur.cur_line())
            cname, cline = cur.parse_ident("index column")
            if cur.peek() is not None and cur.peek().is_punct("("):
                # In Postgres `LOWER(email)` is a function expression; in MySQL `email(191)` on unique index is prefix index
                inner = self._skip_balanced_parens(cur)
                if len(inner) == 1 and inner[0].kind == "NUMBER" and cname.lower() in tstate.live_cols and self.dialect == "mysql":
                    # Prefix index e.g. `CREATE UNIQUE INDEX ... (email(10))` over-claims uniqueness if unique; reject on unique or allow?
                    # Fail-closed on prefix/expression index to avoid unsoundness
                    raise cur.err(f"prefix/expression index key {cname}(...) is not supported", line=cline)
                raise cur.err(f"expression index key {cname}(...) is not supported", line=cline)

            cdef = self._require_live_col(tstate, cname, cur, line=cline)

            if cur.match_word("COLLATE") is not None:
                cur.parse_raw_ident("collation")

            # Optional Postgres operator class (e.g. `varchar_pattern_ops`, `text_ops`) before ASC/DESC/NULLS/`,`/`)`
            pk_tok = cur.peek()
            if (
                pk_tok is not None
                and pk_tok.kind == "WORD"
                and pk_tok.upper not in ("ASC", "DESC", "NULLS")
            ):
                cur.advance()

            cur.match_word("ASC", "DESC")
            if cur.match_word("NULLS") is not None:
                if cur.match_word("FIRST", "LAST") is None:
                    raise cur.err("expected FIRST or LAST after NULLS", line=cline)

            cols.append(cdef)
            if cur.match_punct(",") is not None:
                continue
            break

        if cur.match_punct(")") is None:
            raise cur.err("expected ')' closing CREATE INDEX column list", line=lp.line)
        return cols

    # ---- UPDATE <t> SET <c> = <non_null_expr> WHERE <c> IS NULL ----

    def _parse_update_backfill(self, cur: _Cursor) -> None:
        line = cur.cur_line()
        cur.expect_word("UPDATE")
        cur.match_word("ONLY")

        tkey, tdisp, tline = self._parse_table_ref(cur)
        tstate = self._require_table(tkey, tdisp, cur, line=tline)

        alias: str | None = None
        if cur.match_word("AS") is not None:
            alias, _ = cur.parse_raw_ident("table alias")
        else:
            nxt = cur.peek()
            if nxt is not None and nxt.kind in ("WORD", "QIDENT") and not nxt.is_word("SET"):
                alias, _ = cur.parse_raw_ident("table alias")

        cur.expect_word("SET")

        set_col_name = self._parse_qualified_table_col(cur, tstate, alias=alias)
        cdef = self._require_live_col(tstate, set_col_name, cur, line=cur.cur_line())
        cur.expect_op("=")

        # Collect RHS `<non_null_expr>` up to top-level `WHERE` (rejecting `,` multi-column SET or `FROM`)
        rhs_toks: list[Token] = []
        depth = 0
        while not cur.at_end():
            tok = cur.peek()
            assert tok is not None
            if depth == 0:
                if tok.is_word("WHERE"):
                    break
                if tok.is_punct(","):
                    raise cur.err(
                        "multi-column UPDATE ... SET a = ..., b = ... cannot be lowered to single-column backfill",
                        line=tok.line,
                    )
                if tok.upper in ("FROM", "RETURNING", "ORDER", "LIMIT"):
                    raise cur.err(f"UPDATE with {tok.upper} clause is not supported for backfill", line=tok.line)
            if tok.is_punct("("):
                depth += 1
            elif tok.is_punct(")"):
                depth -= 1
                if depth < 0:
                    raise cur.err("unmatched ')' in UPDATE SET expression", line=tok.line)
            rhs_toks.append(cur.advance())

        if depth != 0:
            raise cur.err("unclosed '(' in UPDATE SET expression", line=line)
        if not rhs_toks:
            raise cur.err(f"missing expression in UPDATE {tstate.name} SET {cdef.name} = ...", line=line)

        if self._expr_is_null(rhs_toks):
            raise cur.err(
                f"UPDATE {tstate.name} SET {cdef.name} = NULL cannot backfill NULL values",
                line=line,
            )

        rhs_core = self._strip_outer_parens(rhs_toks)
        if len(rhs_core) == 1 and rhs_core[0].is_word("DEFAULT") and not cdef.has_default:
            raise cur.err(
                f"UPDATE {tstate.name} SET {cdef.name} = DEFAULT cannot backfill column without non-null default",
                line=line,
            )
        # Validate single bare column reference in `SET new_col = old_col`
        if len(rhs_core) == 1 and rhs_core[0].kind in ("WORD", "QIDENT") and rhs_core[0].upper not in _SQL_LITERAL_NON_COLS and not rhs_core[0].is_word("DEFAULT"):
            ref_col = rhs_core[0].value.lower() if rhs_core[0].kind == "WORD" else rhs_core[0].value
            ref_def = self._require_live_col(tstate, ref_col, cur, line=rhs_core[0].line)
            if ref_def.name.lower() == cdef.name.lower():
                raise cur.err(
                    f"UPDATE {tstate.name} SET {cdef.name} = {cdef.name} WHERE {cdef.name} IS NULL leaves column NULL",
                    line=rhs_core[0].line,
                )
        elif (
            len(rhs_core) == 3
            and rhs_core[0].kind in ("WORD", "QIDENT")
            and rhs_core[1].is_punct(".")
            and rhs_core[2].kind in ("WORD", "QIDENT")
        ):
            qual = rhs_core[0].value.lower()
            valid_quals = {tstate.name.lower()} | ({alias.lower()} if alias else set())
            if qual not in valid_quals:
                raise cur.err(f"unknown table qualifier {rhs_core[0].raw!r} in UPDATE SET expression", line=rhs_core[0].line)
            ref_col = rhs_core[2].value.lower() if rhs_core[2].kind == "WORD" else rhs_core[2].value
            ref_def = self._require_live_col(tstate, ref_col, cur, line=rhs_core[2].line)
            if ref_def.name.lower() == cdef.name.lower():
                raise cur.err(
                    f"UPDATE {tstate.name} SET {cdef.name} = {cdef.name} WHERE {cdef.name} IS NULL leaves column NULL",
                    line=rhs_core[2].line,
                )

        if cur.match_word("WHERE") is None:
            raise cur.err(
                f"arbitrary UPDATE without 'WHERE {cdef.name} IS NULL' is not supported",
                line=line,
            )

        where_toks = cur.tokens[cur.pos :]
        cur.pos = len(cur.tokens)
        if not where_toks:
            raise cur.err("missing predicate after WHERE in UPDATE", line=line)

        wcore = self._strip_outer_parens(where_toks)
        wcol_name = self._extract_where_is_null_col(wcore, tstate, alias=alias, cur=cur, line=line)
        if wcol_name.lower() != cdef.name.lower():
            raise cur.err(
                f"UPDATE SET column {cdef.name!r} must match WHERE '<col> IS NULL' column (got {wcol_name!r})",
                line=line,
            )

        self.migration_started = True
        self.mig_steps.append(f"backfill {tstate.name}.{cdef.name}")

    def _parse_qualified_table_col(
        self, cur: _Cursor, tstate: TableState, *, alias: str | None
    ) -> str:
        first, line = cur.parse_raw_ident("column")
        if cur.match_punct(".") is not None:
            valid_quals = {tstate.name.lower()} | ({alias.lower()} if alias else set())
            if first.lower() not in valid_quals:
                raise cur.err(f"qualifier {first!r} does not match target table {tstate.name!r}", line=line)
            col_name, _ = cur.parse_ident("column")
            return col_name
        _validate_sqlm_ident(first, kind="column", filename=cur.filename, line=line, snippet=cur.snippet)
        return first

    def _extract_where_is_null_col(
        self,
        wcore: Sequence[Token],
        tstate: TableState,
        *,
        alias: str | None,
        cur: _Cursor,
        line: int,
    ) -> str:
        col_tok: Token | None = None
        rest_idx = 0
        if len(wcore) == 3 and wcore[0].kind in ("WORD", "QIDENT"):
            col_tok = wcore[0]
            rest_idx = 1
        elif (
            len(wcore) == 5
            and wcore[0].kind in ("WORD", "QIDENT")
            and wcore[1].is_punct(".")
            and wcore[2].kind in ("WORD", "QIDENT")
        ):
            qual = wcore[0].value.lower()
            valid_quals = {tstate.name.lower()} | ({alias.lower()} if alias else set())
            if qual not in valid_quals:
                raise cur.err(f"WHERE qualifier {wcore[0].raw!r} does not match table {tstate.name!r}", line=line)
            col_tok = wcore[2]
            rest_idx = 3

        if col_tok is None or not wcore[rest_idx].is_word("IS") or not wcore[rest_idx + 1].is_word("NULL"):
            raise cur.err(
                "arbitrary UPDATE WHERE predicate is not supported; expected 'WHERE <col> IS NULL'",
                line=line,
            )
        return col_tok.value.lower() if col_tok.kind == "WORD" else col_tok.value

    # ---- Ordering & Final `.sqlm` Rendering ----

    def _ordered_tables(self) -> list[TableState]:
        """Stable topological order of baseline tables so FK parent tables precede child tables when acyclic."""
        visited: set[str] = set()
        visiting: set[str] = set()
        ordered: list[TableState] = []

        def visit(tkey: str) -> None:
            if tkey in visited:
                return
            if tkey in visiting:
                return
            visiting.add(tkey)
            ts = self.tables[tkey]
            for fk in ts.baseline_fks:
                pkey = fk.parent_table.lower()
                if pkey != tkey and pkey in self.tables:
                    visit(pkey)
            visiting.remove(tkey)
            visited.add(tkey)
            ordered.append(ts)

        for tkey in self.tables_order:
            visit(tkey)
        return ordered

    def build_sqlm(
        self,
        *,
        manifest: ManifestData | None,
        allow_rollback: bool,
        horizon: int | None,
        checks: list[str] | None,
    ) -> str:
        if not self.tables_order:
            raise SqlExtractError("no tables found in SQL inputs or releases manifest")

        releases = list(manifest.releases) if manifest is not None else []
        rel_by_lower: dict[str, ReleaseDef] = {r.name.lower(): r for r in releases}

        # Validate release table references and normalize table casing to canonical TableState.name
        normalized_releases: list[ReleaseDef] = []
        for rel in releases:
            norm_reads: list[tuple[str, str]] = []
            for rt, rc in rel.reads:
                ts = self.tables.get(rt.lower())
                if ts is None:
                    raise SqlExtractError(
                        f"{manifest.source_name if manifest else 'releases'}: release {rel.name!r} reads unknown table {rt!r}"
                    )
                norm_reads.append((ts.name, ts.known_col_names.get(rc.lower(), rc)))

            norm_writes: list[tuple[str, str]] = []
            for wt, wc in rel.writes:
                ts = self.tables.get(wt.lower())
                if ts is None:
                    raise SqlExtractError(
                        f"{manifest.source_name if manifest else 'releases'}: release {rel.name!r} writes unknown table {wt!r}"
                    )
                norm_writes.append((ts.name, ts.known_col_names.get(wc.lower(), wc)))

            norm_sd: list[str] = []
            for sdt in rel.soft_deletes:
                ts = self.tables.get(sdt.lower())
                if ts is None:
                    raise SqlExtractError(
                        f"{manifest.source_name if manifest else 'releases'}: release {rel.name!r} soft_deletes unknown table {sdt!r}"
                    )
                norm_sd.append(ts.name)

            norm_hd: list[str] = []
            for hdt in rel.hard_deletes:
                ts = self.tables.get(hdt.lower())
                if ts is None:
                    raise SqlExtractError(
                        f"{manifest.source_name if manifest else 'releases'}: release {rel.name!r} hard_deletes unknown table {hdt!r}"
                    )
                norm_hd.append(ts.name)

            normalized_releases.append(
                ReleaseDef(
                    name=rel.name,
                    reads=norm_reads,
                    writes=norm_writes,
                    soft_deletes=norm_sd,
                    hard_deletes=norm_hd,
                )
            )

        # Resolve initial_release
        initial_rel_name: str | None = None
        if normalized_releases:
            if manifest is not None and manifest.initial_release is not None:
                matched = rel_by_lower.get(manifest.initial_release.lower())
                if matched is None:
                    raise SqlExtractError(
                        f"{manifest.source_name}: initial_release {manifest.initial_release!r} is not a declared release"
                    )
                initial_rel_name = matched.name
            else:
                initial_rel_name = normalized_releases[0].name
        elif manifest is not None and manifest.initial_release is not None:
            raise SqlExtractError(
                f"{manifest.source_name}: initial_release {manifest.initial_release!r} specified without any [[releases]]"
            )

        # Resolve `deploy_after` insertions against `self.mig_steps` and `self.file_end_step`
        insertions_at_pos: dict[int, list[str]] = {}
        if manifest is not None and manifest.deploy_after:
            total_steps = len(self.mig_steps)
            for rule in manifest.deploy_after:
                r_from = rel_by_lower.get(rule.from_rel.lower())
                r_to = rel_by_lower.get(rule.to_rel.lower())
                if r_from is None:
                    raise SqlExtractError(
                        f"{manifest.source_name}: deploy_after 'from' release {rule.from_rel!r} is not declared"
                    )
                if r_to is None:
                    raise SqlExtractError(
                        f"{manifest.source_name}: deploy_after 'to' release {rule.to_rel!r} is not declared"
                    )
                step_line = f"{rule.kind} {r_from.name} -> {r_to.name}"
                if rule.pods is not None or rule.min_ready is not None:
                    opt_items: list[str] = []
                    if rule.pods is not None:
                        opt_items.append(f"pods: {rule.pods}")
                    if rule.min_ready is not None:
                        opt_items.append(f"min_ready: {rule.min_ready}")
                    step_line += f" ({', '.join(opt_items)})"

                if rule.after_step is not None:
                    if rule.after_step > total_steps:
                        raise SqlExtractError(
                            f"{manifest.source_name}: deploy_after after_step={rule.after_step} exceeds number of extracted migration steps ({total_steps})"
                        )
                    pos = rule.after_step
                else:
                    assert rule.after_file is not None
                    target_file = rule.after_file
                    target_base = Path(target_file).name
                    matches = [
                        step_idx
                        for unit, step_idx in self.file_end_step
                        if target_file in unit.match_names or (
                            "/" not in target_file and "\\" not in target_file and target_base == unit.label
                        )
                    ]
                    if not matches:
                        raise SqlExtractError(
                            f"{manifest.source_name}: deploy_after after_file={target_file!r} did not match any SQL input file"
                        )
                    if len(matches) > 1:
                        raise SqlExtractError(
                            f"{manifest.source_name}: deploy_after after_file={target_file!r} matched multiple SQL input files"
                        )
                    pos = matches[0]

                insertions_at_pos.setdefault(pos, []).append(step_line)

        # Interleave SQL migration steps and deploy_after insertions, and validate any pragma deploy release refs
        final_steps: list[str] = []
        for idx in range(len(self.mig_steps) + 1):
            if idx in insertions_at_pos:
                final_steps.extend(insertions_at_pos[idx])
            if idx < len(self.mig_steps):
                raw_step = self.mig_steps[idx]
                m_dep = _DEPLOY_PRAGMA_RE.match(raw_step)
                if m_dep is not None:
                    dep_kind, r1, r2, opts_raw = m_dep.group(1), m_dep.group(2), m_dep.group(3), m_dep.group(4)
                    r1_def = rel_by_lower.get(r1.lower())
                    r2_def = rel_by_lower.get(r2.lower())
                    if r1_def is None or r2_def is None:
                        missing = r1 if r1_def is None else r2
                        orig = self.mig_step_origins.get(idx)
                        if orig is not None:
                            raise _sql_err(
                                orig[0],
                                orig[1],
                                f"SQL pragma '{raw_step}' references undeclared release {missing!r} (declare it in releases manifest)",
                                orig[2],
                            )
                        raise SqlExtractError(
                            f"SQL pragma '{raw_step}' references undeclared release {missing!r} (declare it in releases manifest)"
                        )
                    opts_suf = f" {opts_raw.strip()}" if opts_raw else ""
                    raw_step = f"{dep_kind} {r1_def.name} -> {r2_def.name}{opts_suf}"
                final_steps.append(raw_step)

        ordered_tables = self._ordered_tables()
        if len(ordered_tables) > MAX_TABLES:
            raise SqlExtractError(
                f"extracted schema declares {len(ordered_tables)} tables, exceeding sql_migration limit of {MAX_TABLES}"
            )
        if len(normalized_releases) > MAX_RELEASES:
            raise SqlExtractError(
                f"releases manifest declares {len(normalized_releases)} releases, exceeding sql_migration limit of {MAX_RELEASES}"
            )
        if len(final_steps) > MAX_RAW_MIG_STMTS:
            raise SqlExtractError(
                f"extracted migration has {len(final_steps)} statements, exceeding sql_migration limit of {MAX_RAW_MIG_STMTS}"
            )

        distinct_cols: set[tuple[str, str]] = set()
        distinct_fks: set[tuple[str, str, str, str, str]] = set()
        for ts in ordered_tables:
            if len(ts.baseline_cols) > MAX_COLS_PER_TABLE:
                raise SqlExtractError(
                    f"table {ts.name!r} declares {len(ts.baseline_cols)} baseline columns, exceeding sql_migration limit of {MAX_COLS_PER_TABLE}"
                )
            for col in ts.baseline_cols:
                distinct_cols.add((ts.name, col.name))
            for fk in ts.baseline_fks:
                distinct_fks.add((ts.name, fk.col, fk.parent_table, fk.parent_col, fk.on_delete or "restrict"))
        for rel in normalized_releases:
            distinct_cols.update(rel.reads)
            distinct_cols.update(rel.writes)
        for st in final_steps:
            toks = st.split()
            op = toks[0]
            if op in ("rolling_deploy", "start_deploy", "complete_deploy"):
                continue
            if op == "rename_column":
                # `rename_column t.old -> new`
                t_part, old_c = toks[1].split(".", 1)
                new_c = toks[3].split(".")[-1]
                distinct_cols.add((t_part, old_c))
                distinct_cols.add((t_part, new_c))
            elif op == "add_fk":
                # `add_fk ct.fkc -> pt.pc [on_delete <od>] [not_valid] [lock_none]`
                ct_part, fkc_part = toks[1].split(".", 1)
                pt_part, pc_part = toks[3].split(".", 1)
                distinct_cols.add((ct_part, fkc_part))
                distinct_cols.add((pt_part, pc_part))
                od_mode = "restrict"
                if "on_delete" in toks[4:]:
                    od_idx = toks.index("on_delete", 4)
                    od_mode = toks[od_idx + 1]
                distinct_fks.add((ct_part, fkc_part, pt_part, pc_part, od_mode))
            else:
                t_part, c_part = toks[1].split(".", 1)
                distinct_cols.add((t_part, c_part))

        if len(distinct_cols) > MAX_TOTAL_COLS:
            raise SqlExtractError(
                f"extracted spec references {len(distinct_cols)} distinct columns, exceeding sql_migration limit of {MAX_TOTAL_COLS}"
            )
        if len(distinct_fks) > MAX_TOTAL_FKS:
            raise SqlExtractError(
                f"extracted spec references {len(distinct_fks)} distinct foreign keys, exceeding sql_migration limit of {MAX_TOTAL_FKS}"
            )

        # Render `.sqlm`
        lines: list[str] = [f"dialect {self.dialect}"]
        if horizon is not None:
            lines.append(f"horizon {horizon}")
        lines.append("")

        for ts in ordered_tables:
            lines.append(f"table {ts.name} {{")
            for col in ts.baseline_cols:
                cparts = [f"  col {col.name}"]
                if col.pk:
                    cparts.append("pk")
                else:
                    cparts.append("not_null" if col.not_null else "nullable")
                if col.has_default:
                    cparts.append("default")
                if col.unique and not col.pk:
                    cparts.append("unique")
                if col.soft_delete:
                    cparts.append("soft_delete")
                lines.append(" ".join(cparts))
            for fk in ts.baseline_fks:
                fparts = [f"  fk {fk.col} -> {fk.parent_table}.{fk.parent_col}"]
                if fk.on_delete is not None:
                    fparts.append(f"on_delete {fk.on_delete}")
                lines.append(" ".join(fparts))
            lines.append("}")
            lines.append("")

        for rel in normalized_releases:
            lines.append(f"release {rel.name} {{")
            reads_str = ", ".join(f"{t}.{c}" for t, c in rel.reads)
            writes_str = ", ".join(f"{t}.{c}" for t, c in rel.writes)
            lines.append(f"  reads: [{reads_str}]")
            lines.append(f"  writes: [{writes_str}]")
            if rel.soft_deletes:
                lines.append(f"  soft_deletes: [{', '.join(rel.soft_deletes)}]")
            if rel.hard_deletes:
                lines.append(f"  hard_deletes: [{', '.join(rel.hard_deletes)}]")
            lines.append("}")
            lines.append("")

        if initial_rel_name is not None:
            lines.append(f"initial_release {initial_rel_name}")
            lines.append("")

        mig_header = "migration allow_rollback {" if allow_rollback else "migration {"
        lines.append(mig_header)
        for st in final_steps:
            lines.append(f"  {st}")
        lines.append("}")

        if checks is not None:
            lines.append("")
            lines.append(f"check {', '.join(checks)}")

        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Public Entrypoint
# ---------------------------------------------------------------------------


def extract_sql_migration(
    inputs: Sequence[Path | str] | Path | str,
    *,
    dialect: str | None = None,
    releases_path: Path | str | None = None,
    allow_rollback: bool = False,
    horizon: int | None = None,
    checks: Sequence[str] | str | None = None,
) -> str:
    """Lower SQL migration file(s)/directory/stdin (+ optional releases manifest) to `.sqlm`."""
    import rust_bridge

    forge_bin = rust_bridge.active_forge_bin()
    if forge_bin is not None:
        return rust_bridge.sql_extract_rust(
            inputs,
            dialect=dialect,
            releases_path=releases_path,
            allow_rollback=allow_rollback,
            horizon=horizon,
            checks=checks,
            forge_bin_path=forge_bin,
        )

    manifest: ManifestData | None = None
    if releases_path is not None:
        rpath = Path(releases_path)
        if not rpath.is_file():
            raise SqlExtractError(f"releases manifest file not found: {rpath}")
        manifest = _parse_manifest(rpath)

    # Resolve effective dialect (explicit argument overrides manifest; default is 'postgres')
    if dialect is None:
        eff_dialect = (manifest.dialect if manifest and manifest.dialect else "postgres")
    else:
        if not isinstance(dialect, str) or dialect.lower() not in SUPPORTED_DIALECTS:
            raise SqlExtractError(
                f"unsupported SQL dialect {dialect!r}; expected one of {', '.join(SUPPORTED_DIALECTS)}"
            )
        eff_dialect = dialect.lower()

    # Resolve effective allow_rollback
    if not isinstance(allow_rollback, bool):
        raise SqlExtractError(f"allow_rollback must be a boolean, got {allow_rollback!r}")
    eff_allow_rollback = allow_rollback or bool(manifest and manifest.allow_rollback)

    # Resolve effective horizon
    eff_horizon = horizon if horizon is not None else (manifest.horizon if manifest else None)
    if eff_horizon is not None:
        if isinstance(eff_horizon, bool) or not isinstance(eff_horizon, int) or eff_horizon < 0 or eff_horizon > MAX_HORIZON:
            raise SqlExtractError(f"horizon must be an integer in 0..{MAX_HORIZON}, got {eff_horizon!r}")

    # Resolve effective checks
    if checks is not None:
        eff_checks: list[str] | None = _normalize_checks(checks, source="checks")
    elif manifest is not None and manifest.checks is not None:
        eff_checks = manifest.checks
    else:
        eff_checks = None

    units = _collect_sql_inputs(inputs)

    extractor = _SqlMigrationExtractor(dialect=eff_dialect)
    if manifest is not None and manifest.tables:
        extractor.load_manifest_tables(manifest)

    for unit in units:
        extractor.process_unit(unit)

    return extractor.build_sqlm(
        manifest=manifest,
        allow_rollback=eff_allow_rollback,
        horizon=eff_horizon,
        checks=eff_checks,
    )
