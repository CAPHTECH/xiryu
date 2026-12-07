"""Untrusted compiler lowering `.sqlm` (`sql_migration` DSFL) specs into `.xry` IR."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

SUPPORTED_DIALECTS = ("postgres", "mysql")
ALL_POLICIES = (
    "read_write_safety",
    "backfill_safety",
    "zero_downtime_lock",
    "fk_integrity",
    "soft_delete_integrity",
)
POLICY_TO_ERR = {
    "read_write_safety": "err_rw",
    "backfill_safety": "err_null_constraint",
    "zero_downtime_lock": "err_blocking_lock",
    "fk_integrity": "err_fk_integrity",
    "soft_delete_integrity": "err_soft_delete",
}

MAX_HORIZON = 32
MAX_TABLES = 4
MAX_COLS_PER_TABLE = 6
MAX_TOTAL_COLS = 12
MAX_RELEASES = 4
MAX_RAW_MIG_STMTS = 12
MAX_TOTAL_FKS = 6
MAX_FK_UNIVERSE = 12

_TOP_DIRECTIVES = (
    "dialect",
    "horizon",
    "table",
    "release",
    "initial_release",
    "migration",
    "assume",
    "check",
)
_COL_MODS = ("pk", "not_null", "nullable", "default", "unique", "soft_delete")
_ADD_COL_MODS = ("nullable", "not_null", "default", "unique")
_ON_DELETE_MODES = ("cascade", "restrict", "set_null")
_MIG_OPS = (
    "add_column",
    "drop_column",
    "rename_column",
    "backfill",
    "set_default",
    "drop_default",
    "add_check_not_null",
    "validate_check",
    "set_not_null",
    "drop_not_null",
    "create_index",
    "add_fk",
    "validate_fk",
    "drop_fk",
    "rolling_deploy",
    "start_deploy",
    "complete_deploy",
)
_ASSUME_COL_PREDS = (
    "col_exists",
    "has_null",
    "not_null",
    "has_default",
    "is_unique",
    "check_nn",
    "check_valid",
    "fk_active",
    "fk_valid",
)

_SQLM_TOKEN_RE = re.compile(
    r"""(?x)
    (?P<WS>[ \t]+)
    | (?P<ARROW>->)
    | (?P<LBRACE>\{)
    | (?P<RBRACE>\})
    | (?P<LBRACK>\[)
    | (?P<RBRACK>\])
    | (?P<LPAREN>\()
    | (?P<RPAREN>\))
    | (?P<COMMA>,)
    | (?P<COLON>:)
    | (?P<DOT>\.)
    | (?P<BANG>!)
    | (?P<SEMI>;)
    | (?P<INT>[0-9]+)
    | (?P<IDENT>[A-Za-z_][A-Za-z0-9_]*)
    | (?P<BAD>.)
    """
)


@dataclass(frozen=True)
class InitialCol:
    name: str
    is_pk: bool
    is_nn: bool
    has_def: bool
    is_uq: bool
    is_sd: bool


@dataclass(frozen=True)
class FKEdge:
    ct: str
    fkc: str
    pt: str
    pc: str
    on_delete: str


@dataclass(frozen=True)
class TableDecl:
    name: str
    cols: tuple[InitialCol, ...]
    soft_delete_col: str | None
    fks: tuple[FKEdge, ...]


@dataclass(frozen=True)
class ReleaseDecl:
    name: str
    reads: tuple[tuple[str, str], ...]
    writes: tuple[tuple[str, str], ...]
    soft_deletes: tuple[str, ...]
    hard_deletes: tuple[str, ...]


@dataclass(frozen=True)
class MigStep:
    op: str
    table: str = ""
    col: str = ""
    new_col: str = ""
    parent_table: str = ""
    parent_col: str = ""
    on_delete: str = "restrict"
    is_nn: bool = False
    has_def: bool = False
    is_uq: bool = False
    not_valid: bool = False
    lock_none: bool = False
    concurrently: bool = False
    r1: str = ""
    r2: str = ""


@dataclass(frozen=True)
class AssumeAtom:
    pred: str
    negated: bool
    table: str = ""
    col: str = ""
    release: str = ""


@dataclass(frozen=True)
class SqlMigSpec:
    dialect: str
    horizon: int
    tables: tuple[TableDecl, ...]
    table_by_name: dict[str, TableDecl]
    releases: tuple[ReleaseDecl, ...]
    initial_release: str | None
    allow_rollback: bool
    steps: tuple[MigStep, ...]
    col_universe: tuple[tuple[str, str], ...]
    init_col_map: dict[tuple[str, str], InitialCol]
    fk_universe: tuple[FKEdge, ...]
    init_fk_indices: frozenset[int]
    sd_tables: tuple[str, ...]
    assumes: tuple[tuple[AssumeAtom, ...], ...]
    checks: tuple[str, ...]


def _err(line_no: int, msg: str) -> ValueError:
    return ValueError(f"sql_migration line {line_no}: {msg}")


def _suggest(word: str, candidates) -> str:
    pool = sorted(set(candidates))
    if not pool:
        return ""
    matches = difflib.get_close_matches(word, pool, n=1, cutoff=0.6)
    return f" (did you mean {matches[0]!r}?)" if matches else ""


def _strip_line_comment(raw_line: str) -> str:
    n = len(raw_line)
    for i, ch in enumerate(raw_line):
        if ch == "#":
            return raw_line[:i]
        if ch == "-" and i + 1 < n and raw_line[i + 1] == "-":
            return raw_line[:i]
    return raw_line


def _lex_sqlm(text: str) -> list[tuple[str, object, int]]:
    tokens: list[tuple[str, object, int]] = []
    for line_no, raw in enumerate(text.split("\n"), start=1):
        if raw.endswith("\r"):
            raw = raw[:-1]
        for ch in raw:
            if (ord(ch) < 32 and ch != "\t") or ch in "\x7f\x85\u2028\u2029":
                raise _err(line_no, f"disallowed control character U+{ord(ch):04X}")
        clean = _strip_line_comment(raw)
        had_tok = False
        for m in _SQLM_TOKEN_RE.finditer(clean):
            kind = m.lastgroup
            assert kind is not None
            lex = m.group()
            if kind == "WS":
                continue
            if kind == "BAD":
                raise _err(line_no, f"unexpected character {lex!r}")
            if kind == "INT":
                if len(lex) > 1 and lex.startswith("0"):
                    raise _err(line_no, f"leading zeros in integer literal {lex!r}")
                tokens.append(("INT", int(lex), line_no))
            else:
                tokens.append((kind, lex, line_no))
            had_tok = True
        if had_tok:
            tokens.append(("NL", "\n", line_no))
    return tokens


class _Stream:
    def __init__(self, tokens: list[tuple[str, object, int]]):
        self.tokens = tokens
        self.pos = 0

    def line(self) -> int:
        if self.pos < len(self.tokens):
            return self.tokens[self.pos][2]
        return self.tokens[-1][2] if self.tokens else 1

    def peek(self) -> tuple[str, object, int] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self) -> tuple[str, object, int]:
        tok = self.peek()
        if tok is None:
            raise _err(self.line(), "unexpected end of file")
        self.pos += 1
        return tok

    def skip_nls(self) -> None:
        while self.pos < len(self.tokens) and self.tokens[self.pos][0] == "NL":
            self.pos += 1

    def skip_seps(self) -> None:
        while self.pos < len(self.tokens) and self.tokens[self.pos][0] in ("NL", "SEMI"):
            self.pos += 1

    def at_stmt_end(self) -> bool:
        tok = self.peek()
        return tok is None or tok[0] in ("NL", "SEMI", "RBRACE")

    def expect_stmt_end(self) -> None:
        tok = self.peek()
        if tok is None:
            return
        if tok[0] in ("NL", "SEMI"):
            self.pos += 1
            return
        if tok[0] == "RBRACE":
            return
        raise _err(tok[2], f"unexpected token {tok[1]!r} at end of directive")

    def expect_kind(self, kind: str, what: str | None = None) -> tuple[object, int]:
        tok = self.take()
        if tok[0] != kind:
            label = what or kind
            raise _err(tok[2], f"expected {label}, got {tok[1]!r}")
        return tok[1], tok[2]

    def expect_ident(self, what: str) -> tuple[str, int]:
        tok = self.take()
        if tok[0] != "IDENT":
            raise _err(tok[2], f"expected {what} identifier, got {tok[1]!r}")
        return str(tok[1]), tok[2]

    def expect_int(self, what: str) -> tuple[int, int]:
        tok = self.take()
        if tok[0] != "INT":
            raise _err(tok[2], f"expected {what} integer, got {tok[1]!r}")
        return int(tok[1]), tok[2]

    def expect_col_ref(self, what: str) -> tuple[str, str, int]:
        tname, ln = self.expect_ident(f"{what} table")
        self.expect_kind("DOT", "'.'")
        cname, _ = self.expect_ident(f"{what} column")
        return tname, cname, ln


def _parse_bracket_col_refs(st: _Stream, table_names: set[str], ln_ctx: int) -> tuple[tuple[str, str], ...]:
    st.skip_nls()
    st.expect_kind("LBRACK", "'['")
    seen: list[tuple[str, str]] = []
    while True:
        st.skip_nls()
        tok = st.peek()
        if tok is None:
            raise _err(ln_ctx, "unclosed '[' list")
        if tok[0] == "RBRACK":
            st.take()
            break
        tname, cname, ref_ln = st.expect_col_ref("column reference")
        if tname not in table_names:
            raise _err(ref_ln, f"undeclared table {tname!r}" + _suggest(tname, table_names))
        pair = (tname, cname)
        if pair not in seen:
            seen.append(pair)
        st.skip_nls()
        nxt = st.peek()
        if nxt is not None and nxt[0] == "COMMA":
            st.take()
    return tuple(seen)


def _parse_bracket_tables(st: _Stream, table_names: set[str], ln_ctx: int) -> tuple[str, ...]:
    st.skip_nls()
    st.expect_kind("LBRACK", "'['")
    seen: list[str] = []
    while True:
        st.skip_nls()
        tok = st.peek()
        if tok is None:
            raise _err(ln_ctx, "unclosed '[' list")
        if tok[0] == "RBRACK":
            st.take()
            break
        tname, ref_ln = st.expect_ident("table")
        if tname not in table_names:
            raise _err(ref_ln, f"undeclared table {tname!r}" + _suggest(tname, table_names))
        if tname not in seen:
            seen.append(tname)
        st.skip_nls()
        nxt = st.peek()
        if nxt is not None and nxt[0] == "COMMA":
            st.take()
    return tuple(seen)


def parse_sqlm(text: str) -> SqlMigSpec:
    st = _Stream(_lex_sqlm(text))

    dialect = "postgres"
    dialect_seen = False
    horizon: int | None = None
    horizon_line = 0
    horizon_seen = False

    raw_tables: list[tuple[int, str, list[InitialCol], list[tuple[int, str]], list[tuple[int, FKEdge]]]] = []
    seen_table_names: set[str] = set()

    raw_releases: list[tuple[int, str, int]] = []
    # Because releases/migrations/assumes reference tables, parse in two clean passes or enforce/collect:
    # Actually we can parse release/migration tokens into AST records first and validate table names right after!
    raw_rel_ast: list[tuple[int, str, list[tuple[int, str, str]], list[tuple[int, str, str]], list[tuple[int, str]], list[tuple[int, str]]]] = []
    seen_rel_names: set[str] = set()
    initial_release: str | None = None
    init_rel_line = 0
    init_rel_seen = False

    migration_seen = False
    allow_rollback = False
    raw_mig_steps: list[tuple[int, MigStep]] = []

    raw_assumes: list[list[tuple[int, AssumeAtom]]] = []
    raw_checks: list[tuple[int, str]] = []

    st.skip_seps()
    while st.peek() is not None:
        kw, ln = st.expect_ident("top-level directive")
        if kw == "dialect":
            if dialect_seen:
                raise _err(ln, "duplicate `dialect` directive")
            dval, dln = st.expect_ident("dialect")
            if dval not in SUPPORTED_DIALECTS:
                raise _err(dln, f"unsupported dialect {dval!r} (expected 'postgres' or 'mysql')")
            dialect = dval
            dialect_seen = True
            st.expect_stmt_end()
        elif kw == "horizon":
            if horizon_seen:
                raise _err(ln, "duplicate `horizon` directive")
            hval, hln = st.expect_int("horizon")
            if hval < 0 or hval > MAX_HORIZON:
                raise _err(hln, f"horizon must be in 0..{MAX_HORIZON}, got {hval}")
            horizon = hval
            horizon_line = hln
            horizon_seen = True
            st.expect_stmt_end()
        elif kw == "table":
            tname, tln = st.expect_ident("table")
            if tname in seen_table_names:
                raise _err(tln, f"duplicate table {tname!r}")
            if len(raw_tables) >= MAX_TABLES:
                raise _err(tln, f"table count exceeds maximum {MAX_TABLES}")
            seen_table_names.add(tname)
            st.skip_nls()
            st.expect_kind("LBRACE", "'{'")
            cols: list[InitialCol] = []
            col_names: set[str] = set()
            sd_directives: list[tuple[int, str]] = []
            fks: list[tuple[int, FKEdge]] = []
            fk_cols: set[str] = set()

            st.skip_seps()
            while True:
                tok = st.peek()
                if tok is None:
                    raise _err(tln, f"unclosed `table {tname}` block")
                if tok[0] == "RBRACE":
                    st.take()
                    break
                tkw, kln = st.expect_ident("table directive")
                if tkw == "col":
                    cname, cln = st.expect_ident("column")
                    if cname in col_names:
                        raise _err(cln, f"duplicate column {cname!r} in table {tname!r}")
                    if len(cols) >= MAX_COLS_PER_TABLE:
                        raise _err(cln, f"table {tname!r} exceeds maximum {MAX_COLS_PER_TABLE} columns")
                    mods: set[str] = set()
                    while not st.at_stmt_end():
                        mod, mln = st.expect_ident("column modifier")
                        if mod not in _COL_MODS:
                            raise _err(mln, f"unknown column modifier {mod!r}" + _suggest(mod, _COL_MODS))
                        if mod in mods:
                            raise _err(mln, f"duplicate column modifier {mod!r}")
                        mods.add(mod)
                    if "not_null" in mods and "nullable" in mods:
                        raise _err(cln, f"column {tname}.{cname} cannot be both `not_null` and `nullable`")
                    if "pk" in mods and "nullable" in mods:
                        raise _err(cln, f"primary key column {tname}.{cname} cannot be `nullable`")
                    is_pk = "pk" in mods
                    is_nn = is_pk or ("not_null" in mods)
                    is_uq = is_pk or ("unique" in mods)
                    cols.append(
                        InitialCol(
                            name=cname,
                            is_pk=is_pk,
                            is_nn=is_nn,
                            has_def=("default" in mods),
                            is_uq=is_uq,
                            is_sd=("soft_delete" in mods),
                        )
                    )
                    col_names.add(cname)
                    st.expect_stmt_end()
                elif tkw == "soft_delete":
                    sdc, sln = st.expect_ident("soft_delete column")
                    sd_directives.append((sln, sdc))
                    st.expect_stmt_end()
                elif tkw == "fk":
                    fkc, fln = st.expect_ident("fk column")
                    st.expect_kind("ARROW", "'->'")
                    pt, pc, _ = st.expect_col_ref("fk parent")
                    od = "restrict"
                    if not st.at_stmt_end():
                        od_kw, oln = st.expect_ident("on_delete")
                        if od_kw != "on_delete":
                            raise _err(oln, f"expected `on_delete`, got {od_kw!r}")
                        od_val, ovln = st.expect_ident("on_delete mode")
                        if od_val not in _ON_DELETE_MODES:
                            raise _err(ovln, f"invalid on_delete mode {od_val!r} (expected cascade, restrict, or set_null)")
                        od = od_val
                    if fkc in fk_cols:
                        raise _err(fln, f"duplicate `fk` on column {tname}.{fkc}")
                    fk_cols.add(fkc)
                    fks.append((fln, FKEdge(tname, fkc, pt, pc, od)))
                    st.expect_stmt_end()
                else:
                    raise _err(kln, f"unknown table directive {tkw!r}" + _suggest(tkw, ("col", "fk", "soft_delete")))
                st.skip_seps()

            if not cols:
                raise _err(tln, f"table {tname!r} must declare at least 1 column")
            raw_tables.append((tln, tname, cols, sd_directives, fks))
            st.expect_stmt_end()
        elif kw == "release":
            rname, rln = st.expect_ident("release")
            if rname in seen_rel_names:
                raise _err(rln, f"duplicate release {rname!r}")
            if len(raw_rel_ast) >= MAX_RELEASES:
                raise _err(rln, f"release count exceeds maximum {MAX_RELEASES}")
            seen_rel_names.add(rname)
            st.skip_nls()
            st.expect_kind("LBRACE", "'{'")
            seen_fields: set[str] = set()
            r_reads: list[tuple[int, str, str]] = []
            r_writes: list[tuple[int, str, str]] = []
            r_sdel: list[tuple[int, str]] = []
            r_hdel: list[tuple[int, str]] = []

            st.skip_seps()
            while True:
                tok = st.peek()
                if tok is None:
                    raise _err(rln, f"unclosed `release {rname}` block")
                if tok[0] == "RBRACE":
                    st.take()
                    break
                fkw, fln = st.expect_ident("release clause")
                if fkw not in ("reads", "writes", "soft_deletes", "hard_deletes"):
                    raise _err(
                        fln,
                        f"unknown release clause {fkw!r}"
                        + _suggest(fkw, ("reads", "writes", "soft_deletes", "hard_deletes")),
                    )
                if fkw in seen_fields:
                    raise _err(fln, f"duplicate `{fkw}` in release {rname!r}")
                seen_fields.add(fkw)
                st.skip_nls()
                st.expect_kind("COLON", "':'")
                st.skip_nls()
                st.expect_kind("LBRACK", "'['")
                if fkw in ("reads", "writes"):
                    target_list = r_reads if fkw == "reads" else r_writes
                    seen_pairs: set[tuple[str, str]] = set()
                    while True:
                        st.skip_nls()
                        pk = st.peek()
                        if pk is None:
                            raise _err(fln, f"unclosed '[' in `{fkw}`")
                        if pk[0] == "RBRACK":
                            st.take()
                            break
                        tn, cn, cln = st.expect_col_ref(fkw)
                        if (tn, cn) not in seen_pairs:
                            seen_pairs.add((tn, cn))
                            target_list.append((cln, tn, cn))
                        st.skip_nls()
                        if st.peek() is not None and st.peek()[0] == "COMMA":  # type: ignore[index]
                            st.take()
                else:
                    target_tlist = r_sdel if fkw == "soft_deletes" else r_hdel
                    seen_ts: set[str] = set()
                    while True:
                        st.skip_nls()
                        pk = st.peek()
                        if pk is None:
                            raise _err(fln, f"unclosed '[' in `{fkw}`")
                        if pk[0] == "RBRACK":
                            st.take()
                            break
                        tn, t_ln = st.expect_ident(fkw)
                        if tn not in seen_ts:
                            seen_ts.add(tn)
                            target_tlist.append((t_ln, tn))
                        st.skip_nls()
                        if st.peek() is not None and st.peek()[0] == "COMMA":  # type: ignore[index]
                            st.take()
                st.skip_seps()
            raw_rel_ast.append((rln, rname, r_reads, r_writes, r_sdel, r_hdel))
            st.expect_stmt_end()
        elif kw == "initial_release":
            if init_rel_seen:
                raise _err(ln, "duplicate `initial_release` directive")
            ir_name, ir_ln = st.expect_ident("initial_release")
            initial_release = ir_name
            init_rel_line = ir_ln
            init_rel_seen = True
            st.expect_stmt_end()
        elif kw == "migration":
            if migration_seen:
                raise _err(ln, "duplicate `migration` block")
            migration_seen = True
            st.skip_nls()
            nxt = st.peek()
            if nxt is not None and nxt[0] == "IDENT":
                opt_kw, oln = st.expect_ident("migration modifier")
                if opt_kw != "allow_rollback":
                    raise _err(oln, f"expected `allow_rollback` or '{{', got {opt_kw!r}")
                allow_rollback = True
                st.skip_nls()
            st.expect_kind("LBRACE", "'{'")
            raw_count = 0
            st.skip_seps()
            while True:
                tok = st.peek()
                if tok is None:
                    raise _err(ln, "unclosed `migration` block")
                if tok[0] == "RBRACE":
                    st.take()
                    break
                op, oln = st.expect_ident("migration statement")
                if op not in _MIG_OPS:
                    raise _err(oln, f"unknown migration statement {op!r}" + _suggest(op, _MIG_OPS))
                raw_count += 1
                if raw_count > MAX_RAW_MIG_STMTS:
                    raise _err(oln, f"migration exceeds maximum {MAX_RAW_MIG_STMTS} statements")
                raw_mig_steps.extend(_parse_one_mig_stmt(st, op, oln))
                st.expect_stmt_end()
                st.skip_seps()
            st.expect_stmt_end()
        elif kw == "assume":
            conj: list[tuple[int, AssumeAtom]] = []
            while True:
                neg = False
                pk = st.peek()
                if pk is not None and pk[0] == "BANG":
                    st.take()
                    neg = True
                pred, pln = st.expect_ident("assume predicate")
                st.expect_kind("LPAREN", "'('")
                st.skip_nls()
                if pred in _ASSUME_COL_PREDS:
                    tn, cn, _ = st.expect_col_ref(pred)
                    atom = AssumeAtom(pred=pred, negated=neg, table=tn, col=cn)
                elif pred == "active":
                    rn, _ = st.expect_ident("release")
                    atom = AssumeAtom(pred=pred, negated=neg, release=rn)
                elif pred == "soft_deleted":
                    tn, _ = st.expect_ident("table")
                    atom = AssumeAtom(pred=pred, negated=neg, table=tn)
                else:
                    raise _err(
                        pln,
                        f"unknown assume predicate {pred!r}"
                        + _suggest(pred, (*_ASSUME_COL_PREDS, "active", "soft_deleted")),
                    )
                st.skip_nls()
                st.expect_kind("RPAREN", "')'")
                conj.append((pln, atom))
                nxt = st.peek()
                if nxt is not None and nxt[0] == "IDENT" and nxt[1] == "and":
                    st.take()
                    st.skip_nls()
                    continue
                break
            st.expect_stmt_end()
            raw_assumes.append(conj)
        elif kw == "check":
            while True:
                pol, pln = st.expect_ident("policy")
                if pol not in ALL_POLICIES:
                    raise _err(pln, f"unknown check policy {pol!r}" + _suggest(pol, ALL_POLICIES))
                raw_checks.append((pln, pol))
                if st.peek() is not None and st.peek()[0] == "COMMA":  # type: ignore[index]
                    st.take()
                    st.skip_nls()
                    continue
                break
            st.expect_stmt_end()
        else:
            raise _err(ln, f"unknown directive {kw!r}" + _suggest(kw, _TOP_DIRECTIVES))
        st.skip_seps()

    if not raw_tables:
        raise ValueError("sql_migration: spec must declare at least 1 `table`")

    # 1. Finalize tables and initial columns / FKs.
    table_map_cols: dict[str, dict[str, InitialCol]] = {}
    table_sd_col: dict[str, str | None] = {}
    for tln, tname, cols, sd_dirs, _fks in raw_tables:
        cmap = {c.name: c for c in cols}
        sd_chosen: str | None = None
        for c in cols:
            if c.is_sd:
                if sd_chosen is not None and sd_chosen != c.name:
                    raise _err(tln, f"table {tname!r} marks multiple `soft_delete` columns ({sd_chosen!r}, {c.name!r})")
                sd_chosen = c.name
        seen_sd_dir: set[str] = set()
        for sln, sdc in sd_dirs:
            if sdc not in cmap:
                raise _err(sln, f"undeclared column {sdc!r} in `soft_delete` of table {tname!r}" + _suggest(sdc, cmap))
            if sdc in seen_sd_dir:
                raise _err(sln, f"duplicate `soft_delete {sdc}` directive in table {tname!r}")
            seen_sd_dir.add(sdc)
            if sd_chosen is not None and sd_chosen != sdc:
                raise _err(sln, f"table {tname!r} marks multiple `soft_delete` columns ({sd_chosen!r}, {sdc!r})")
            sd_chosen = sdc
        table_map_cols[tname] = cmap
        table_sd_col[tname] = sd_chosen

    tables_list: list[TableDecl] = []
    col_universe_list: list[tuple[str, str]] = []
    init_col_map: dict[tuple[str, str], InitialCol] = {}
    fk_universe_list: list[FKEdge] = []
    init_fk_indices: set[int] = set()

    for tln, tname, cols, _sd_dirs, fks in raw_tables:
        sd_c = table_sd_col[tname]
        norm_cols: list[InitialCol] = []
        for c in cols:
            nc = InitialCol(c.name, c.is_pk, c.is_nn, c.has_def, c.is_uq, c.name == sd_c)
            norm_cols.append(nc)
            col_universe_list.append((tname, c.name))
            init_col_map[(tname, c.name)] = nc
        valid_fks: list[FKEdge] = []
        for fln, edge in fks:
            if edge.fkc not in table_map_cols[tname]:
                raise _err(
                    fln,
                    f"undeclared fk column {edge.fkc!r} in table {tname!r}" + _suggest(edge.fkc, table_map_cols[tname]),
                )
            if edge.pt not in table_map_cols:
                raise _err(fln, f"undeclared parent table {edge.pt!r} in `fk`" + _suggest(edge.pt, table_map_cols))
            if edge.pc not in table_map_cols[edge.pt]:
                raise _err(
                    fln,
                    f"undeclared parent column {edge.pt}.{edge.pc} in `fk`"
                    + _suggest(edge.pc, table_map_cols[edge.pt]),
                )
            if (edge.ct, edge.fkc) == (edge.pt, edge.pc):
                raise _err(fln, f"self-column foreign key {tname}.{edge.fkc} -> {edge.pt}.{edge.pc} is invalid")
            if not table_map_cols[edge.pt][edge.pc].is_uq:
                raise _err(
                    fln,
                    f"foreign key parent column {edge.pt}.{edge.pc} must be `pk` or `unique`",
                )
            if edge not in fk_universe_list:
                if len(fk_universe_list) >= MAX_TOTAL_FKS:
                    raise _err(fln, f"total foreign keys exceed maximum {MAX_TOTAL_FKS}")
                fk_universe_list.append(edge)
            init_fk_indices.add(fk_universe_list.index(edge))
            valid_fks.append(edge)
        tables_list.append(TableDecl(tname, tuple(norm_cols), sd_c, tuple(valid_fks)))

    table_by_name = {t.name: t for t in tables_list}

    def add_col_to_universe(ln_ref: int, tn: str, cn: str) -> None:
        if tn not in table_by_name:
            raise _err(ln_ref, f"undeclared table {tn!r}" + _suggest(tn, table_by_name))
        if (tn, cn) not in col_universe_list:
            if len(col_universe_list) >= MAX_TOTAL_COLS:
                raise _err(ln_ref, f"total distinct columns across spec exceed maximum {MAX_TOTAL_COLS}")
            col_universe_list.append((tn, cn))

    # 2. Finalize releases & initial_release.
    releases_list: list[ReleaseDecl] = []
    for _rln, rname, r_reads, r_writes, r_sdel, r_hdel in raw_rel_ast:
        for cln, tn, cn in r_reads:
            add_col_to_universe(cln, tn, cn)
        for cln, tn, cn in r_writes:
            add_col_to_universe(cln, tn, cn)
        for t_ln, tn in r_sdel:
            if tn not in table_by_name:
                raise _err(t_ln, f"undeclared table {tn!r} in `soft_deletes`" + _suggest(tn, table_by_name))
        for t_ln, tn in r_hdel:
            if tn not in table_by_name:
                raise _err(t_ln, f"undeclared table {tn!r} in `hard_deletes`" + _suggest(tn, table_by_name))
        releases_list.append(
            ReleaseDecl(
                name=rname,
                reads=tuple((tn, cn) for _, tn, cn in r_reads),
                writes=tuple((tn, cn) for _, tn, cn in r_writes),
                soft_deletes=tuple(tn for _, tn in r_sdel),
                hard_deletes=tuple(tn for _, tn in r_hdel),
            )
        )

    rel_names = {r.name for r in releases_list}
    if not releases_list:
        if init_rel_seen:
            raise _err(init_rel_line, "`initial_release` cannot be specified when no `release` is declared")
        eff_init_rel = None
    else:
        if init_rel_seen:
            assert initial_release is not None
            if initial_release not in rel_names:
                raise _err(
                    init_rel_line,
                    f"undeclared initial_release {initial_release!r}" + _suggest(initial_release, rel_names),
                )
            eff_init_rel = initial_release
        else:
            eff_init_rel = releases_list[0].name

    # 3. Validate migration steps and expand column / FK universes.
    steps_list: list[MigStep] = []
    step_lines: list[int] = []
    for sln, step in raw_mig_steps:
        if dialect == "mysql":
            if step.op == "create_index" and step.concurrently:
                raise _err(sln, "MySQL does not support `concurrently` in `create_index`")
            if step.op == "add_fk" and step.lock_none:
                raise _err(sln, "MySQL `add_fk` does not support `lock_none` (requires shared lock)")
            if step.op == "add_fk" and step.not_valid:
                raise _err(sln, "MySQL `add_fk` does not support `not_valid` (`NOT VALID` is PostgreSQL-only)")
        elif dialect == "postgres":
            if step.op in ("set_not_null", "create_index", "add_fk") and step.lock_none:
                raise _err(sln, f"PostgreSQL `{step.op}` does not support `lock_none` (`lock_none` is MySQL-only)")

        if step.op in ("start_deploy", "complete_deploy"):
            if step.r1 not in rel_names:
                raise _err(sln, f"undeclared release {step.r1!r} in `{step.op}`" + _suggest(step.r1, rel_names))
            if step.r2 not in rel_names:
                raise _err(sln, f"undeclared release {step.r2!r} in `{step.op}`" + _suggest(step.r2, rel_names))
            if step.r1 == step.r2:
                raise _err(sln, f"`{step.op}` source and target release must be distinct ({step.r1!r})")
        elif step.op == "rename_column":
            add_col_to_universe(sln, step.table, step.col)
            add_col_to_universe(sln, step.table, step.new_col)
        elif step.op == "add_fk":
            add_col_to_universe(sln, step.table, step.col)
            add_col_to_universe(sln, step.parent_table, step.parent_col)
            if (step.table, step.col) == (step.parent_table, step.parent_col):
                raise _err(sln, f"self-column foreign key {step.table}.{step.col} is invalid")
            edge = FKEdge(step.table, step.col, step.parent_table, step.parent_col, step.on_delete)
            if edge not in fk_universe_list:
                if len(fk_universe_list) >= MAX_TOTAL_FKS:
                    raise _err(sln, f"total foreign keys exceed maximum {MAX_TOTAL_FKS}")
                fk_universe_list.append(edge)
        else:
            add_col_to_universe(sln, step.table, step.col)
        steps_list.append(step)
        step_lines.append(sln)

    # Fixpoint over `rename_column` steps so child FKs remain tracked under renamed column names.
    fk_changed = True
    while fk_changed:
        fk_changed = False
        for sln, step in zip(step_lines, steps_list):
            if step.op != "rename_column":
                continue
            for e in list(fk_universe_list):
                if (e.ct, e.fkc) == (step.table, step.col):
                    derived = FKEdge(step.table, step.new_col, e.pt, e.pc, e.on_delete)
                    if derived not in fk_universe_list:
                        if len(fk_universe_list) >= MAX_FK_UNIVERSE:
                            raise _err(
                                sln,
                                f"derived foreign key universe exceeds maximum {MAX_FK_UNIVERSE}",
                            )
                        fk_universe_list.append(derived)
                        fk_changed = True

    col_set = set(col_universe_list)

    # 4. Validate assumes.
    assumes_list: list[tuple[AssumeAtom, ...]] = []
    assume_sd_tables: set[str] = set()
    for conj in raw_assumes:
        atoms_out: list[AssumeAtom] = []
        for aln, atom in conj:
            if atom.pred in _ASSUME_COL_PREDS:
                if atom.table not in table_by_name:
                    raise _err(aln, f"undeclared table {atom.table!r} in `assume`" + _suggest(atom.table, table_by_name))
                if (atom.table, atom.col) not in col_set:
                    table_cols = [c for (t, c) in col_universe_list if t == atom.table]
                    raise _err(
                        aln,
                        f"unknown column {atom.table}.{atom.col} in `assume`" + _suggest(atom.col, table_cols),
                    )
            elif atom.pred == "active":
                if atom.release not in rel_names:
                    raise _err(
                        aln,
                        f"undeclared release {atom.release!r} in `assume active(...)`"
                        + _suggest(atom.release, rel_names),
                    )
            elif atom.pred == "soft_deleted":
                if atom.table not in table_by_name:
                    raise _err(
                        aln,
                        f"undeclared table {atom.table!r} in `assume soft_deleted(...)`"
                        + _suggest(atom.table, table_by_name),
                    )
                assume_sd_tables.add(atom.table)
            atoms_out.append(atom)
        assumes_list.append(tuple(atoms_out))

    # 5. Validate checks.
    if not raw_checks:
        checks_tup = ALL_POLICIES
    else:
        seen_pols: set[str] = set()
        for cln, pol in raw_checks:
            if pol in seen_pols:
                raise _err(cln, f"duplicate policy {pol!r} in `check`")
            seen_pols.add(pol)
        checks_tup = tuple(p for p in ALL_POLICIES if p in seen_pols)

    # 6. Soft-delete tables universe (tables in declaration order participating in soft-delete).
    rel_sdel_tables = {tn for r in releases_list for tn in r.soft_deletes}
    sd_tables = tuple(
        t.name
        for t in tables_list
        if t.soft_delete_col is not None or t.name in rel_sdel_tables or t.name in assume_sd_tables
    )

    has_sdel_traffic = any(r.soft_deletes for r in releases_list)
    extra_post = 2 if (releases_list and (allow_rollback or has_sdel_traffic)) else (1 if releases_list else 0)
    min_horizon = len(steps_list) + extra_post
    if horizon is not None:
        if horizon < min_horizon:
            detail_parts: list[str] = []
            if releases_list:
                detail_parts.append("post-migration release traffic")
                if allow_rollback:
                    detail_parts.append("rollback")
                if has_sdel_traffic:
                    detail_parts.append("soft-delete traffic")
            extra_desc = f" plus {' + '.join(detail_parts)}" if detail_parts else ""
            raise _err(
                horizon_line,
                f"horizon {horizon} is too short for {len(steps_list)} migration step(s){extra_desc}: "
                f"minimum execution lower bound is {min_horizon} "
                f"(deeper interleavings may require a larger horizon, or omit `horizon` to use default {len(steps_list) + 4})",
            )
        eff_horizon = horizon
    else:
        eff_horizon = len(steps_list) + 4

    return SqlMigSpec(
        dialect=dialect,
        horizon=eff_horizon,
        tables=tuple(tables_list),
        table_by_name=table_by_name,
        releases=tuple(releases_list),
        initial_release=eff_init_rel,
        allow_rollback=allow_rollback,
        steps=tuple(steps_list),
        col_universe=tuple(col_universe_list),
        init_col_map=init_col_map,
        fk_universe=tuple(fk_universe_list),
        init_fk_indices=frozenset(init_fk_indices),
        sd_tables=sd_tables,
        assumes=tuple(assumes_list),
        checks=checks_tup,
    )


def _parse_one_mig_stmt(st: _Stream, op: str, ln: int) -> list[tuple[int, MigStep]]:
    if op == "add_column":
        tn, cn, _ = st.expect_col_ref(op)
        mods: set[str] = set()
        while not st.at_stmt_end():
            m, mln = st.expect_ident("add_column modifier")
            if m not in _ADD_COL_MODS:
                raise _err(mln, f"unknown `add_column` modifier {m!r}" + _suggest(m, _ADD_COL_MODS))
            if m in mods:
                raise _err(mln, f"duplicate `add_column` modifier {m!r}")
            mods.add(m)
        if "nullable" in mods and "not_null" in mods:
            raise _err(ln, "`add_column` cannot specify both `nullable` and `not_null`")
        return [
            (
                ln,
                MigStep(
                    op="add_column",
                    table=tn,
                    col=cn,
                    is_nn=("not_null" in mods),
                    has_def=("default" in mods),
                    is_uq=("unique" in mods),
                ),
            )
        ]

    if op in ("drop_column", "backfill", "set_default", "drop_default", "validate_check", "drop_not_null", "validate_fk", "drop_fk"):
        tn, cn, _ = st.expect_col_ref(op)
        return [(ln, MigStep(op=op, table=tn, col=cn))]

    if op == "rename_column":
        tn, old_c, _ = st.expect_col_ref(op)
        st.expect_kind("ARROW", "'->'")
        rhs1, rln = st.expect_ident("new column")
        if st.peek() is not None and st.peek()[0] == "DOT":  # type: ignore[index]
            st.take()
            new_c, _ = st.expect_ident("new column")
            if rhs1 != tn:
                raise _err(rln, f"`rename_column` target table {rhs1!r} must match {tn!r}")
        else:
            new_c = rhs1
        if old_c == new_c:
            raise _err(rln, f"`rename_column` old and new column names must differ ({old_c!r})")
        return [(ln, MigStep(op="rename_column", table=tn, col=old_c, new_col=new_c))]

    if op == "add_check_not_null":
        tn, cn, _ = st.expect_col_ref(op)
        nv = False
        if not st.at_stmt_end():
            m, mln = st.expect_ident("not_valid")
            if m != "not_valid":
                raise _err(mln, f"expected `not_valid`, got {m!r}")
            nv = True
        return [(ln, MigStep(op="add_check_not_null", table=tn, col=cn, not_valid=nv))]

    if op == "set_not_null":
        tn, cn, _ = st.expect_col_ref(op)
        lnone = False
        if not st.at_stmt_end():
            m, mln = st.expect_ident("lock_none")
            if m != "lock_none":
                raise _err(mln, f"expected `lock_none`, got {m!r}")
            lnone = True
        return [(ln, MigStep(op="set_not_null", table=tn, col=cn, lock_none=lnone))]

    if op == "create_index":
        tn, cn, _ = st.expect_col_ref(op)
        mods_ci: set[str] = set()
        allowed_ci = ("unique", "concurrently", "lock_none")
        while not st.at_stmt_end():
            m, mln = st.expect_ident("create_index modifier")
            if m not in allowed_ci:
                raise _err(mln, f"unknown `create_index` modifier {m!r}" + _suggest(m, allowed_ci))
            if m in mods_ci:
                raise _err(mln, f"duplicate `create_index` modifier {m!r}")
            mods_ci.add(m)
        return [
            (
                ln,
                MigStep(
                    op="create_index",
                    table=tn,
                    col=cn,
                    is_uq=("unique" in mods_ci),
                    concurrently=("concurrently" in mods_ci),
                    lock_none=("lock_none" in mods_ci),
                ),
            )
        ]

    if op == "add_fk":
        tn, cn, _ = st.expect_col_ref(op)
        st.expect_kind("ARROW", "'->'")
        pt, pc, _ = st.expect_col_ref("parent")
        od = "restrict"
        seen_od = False
        nv = False
        lnone = False
        while not st.at_stmt_end():
            m, mln = st.expect_ident("add_fk modifier")
            if m == "on_delete":
                if seen_od:
                    raise _err(mln, "duplicate `on_delete` in `add_fk`")
                od_v, ovln = st.expect_ident("on_delete mode")
                if od_v not in _ON_DELETE_MODES:
                    raise _err(ovln, f"invalid on_delete mode {od_v!r}")
                od = od_v
                seen_od = True
            elif m == "not_valid":
                if nv:
                    raise _err(mln, "duplicate `not_valid` in `add_fk`")
                nv = True
            elif m == "lock_none":
                if lnone:
                    raise _err(mln, "duplicate `lock_none` in `add_fk`")
                lnone = True
            else:
                raise _err(mln, f"unknown `add_fk` modifier {m!r}" + _suggest(m, ("on_delete", "not_valid", "lock_none")))
        return [
            (
                ln,
                MigStep(
                    op="add_fk",
                    table=tn,
                    col=cn,
                    parent_table=pt,
                    parent_col=pc,
                    on_delete=od,
                    not_valid=nv,
                    lock_none=lnone,
                ),
            )
        ]

    if op in ("rolling_deploy", "start_deploy", "complete_deploy"):
        r1, _ = st.expect_ident("source release")
        st.expect_kind("ARROW", "'->'")
        r2, _ = st.expect_ident("target release")
        if op == "rolling_deploy" and st.peek() is not None and st.peek()[0] == "LPAREN":  # type: ignore[index]
            st.take()
            seen_opts: dict[str, int] = {}
            while True:
                st.skip_nls()
                pk = st.peek()
                if pk is None:
                    raise _err(ln, "unclosed '(' in `rolling_deploy`")
                if pk[0] == "RPAREN":
                    st.take()
                    break
                okw, oln = st.expect_ident("rolling_deploy option")
                if okw not in ("pods", "min_ready"):
                    raise _err(oln, f"unknown `rolling_deploy` option {okw!r} (expected 'pods' or 'min_ready')")
                if okw in seen_opts:
                    raise _err(oln, f"duplicate `{okw}` in `rolling_deploy`")
                st.skip_nls()
                st.expect_kind("COLON", "':'")
                st.skip_nls()
                oval, vln = st.expect_int(okw)
                if okw == "pods" and oval < 1:
                    raise _err(vln, "`pods` must be >= 1")
                seen_opts[okw] = oval
                st.skip_nls()
                if st.peek() is not None and st.peek()[0] == "COMMA":  # type: ignore[index]
                    st.take()
            if "pods" in seen_opts and "min_ready" in seen_opts and seen_opts["min_ready"] > seen_opts["pods"]:
                raise _err(ln, "`min_ready` cannot exceed `pods`")
        if op == "rolling_deploy":
            return [
                (ln, MigStep(op="start_deploy", r1=r1, r2=r2)),
                (ln, MigStep(op="complete_deploy", r1=r1, r2=r2)),
            ]
        return [(ln, MigStep(op=op, r1=r1, r2=r2))]

    raise _err(ln, f"unsupported migration op {op!r}")


def _col_suf(t: str, c: str) -> str:
    return f"{len(t)}_{t}__{c}"


def _iff(next_var: str, expr: str) -> str:
    return f"(next.{next_var} <-> ({expr}))"


def _ite_const(cond_var: str, cur_var: str, new_const: bool) -> str:
    return f"({cur_var} or not {cond_var})" if new_const else f"({cond_var} and {cur_var})"


def _disj(terms: list[str]) -> str:
    if not terms:
        return "false"
    if len(terms) == 1:
        return terms[0]
    return "(" + " or ".join(terms) + ")"


def _xry_assume_atom(atom: AssumeAtom, fk_universe: tuple[FKEdge, ...]) -> str:
    if atom.pred == "active":
        base = f"rel_active_{atom.release}"
    elif atom.pred == "soft_deleted":
        base = f"tbl_sd_{atom.table}"
    elif atom.pred in ("fk_active", "fk_valid"):
        prefix = "fk_act" if atom.pred == "fk_active" else "fk_val"
        ks = [k for k, e in enumerate(fk_universe) if (e.ct, e.fkc) == (atom.table, atom.col)]
        base = _disj([f"{prefix}_{k}" for k in ks])
    else:
        s = _col_suf(atom.table, atom.col)
        mp = {
            "col_exists": f"col_ex_{s}",
            "has_null": f"col_null_{s}",
            "not_null": f"col_nn_{s}",
            "has_default": f"col_def_{s}",
            "is_unique": f"col_uq_{s}",
            "check_nn": f"col_chknn_{s}",
            "check_valid": f"col_chkval_{s}",
        }
        base = mp[atom.pred]
    return f"(not {base})" if atom.negated else base


def translate(text: str) -> str:
    """Lower a `.sqlm` specification into `.xry` IR (`mode bmc`)."""
    spec = parse_sqlm(text)
    num_mig = len(spec.steps)
    has_rb_var = spec.allow_rollback and len(spec.releases) >= 1

    lines: list[str] = [
        "mode bmc",
        f"steps {spec.horizon}",
        f"int mig_pc 0..{num_mig}",
    ]
    if has_rb_var:
        rb_vals = " | ".join(["rel_none", *(f"rel_{r.name}" for r in spec.releases)])
        lines.append(f"enum prev_rel = {rb_vals}")

    for pol in ALL_POLICIES:
        lines.append(f"var {POLICY_TO_ERR[pol]}")
    for r in spec.releases:
        lines.append(f"var rel_active_{r.name}")
    for tn in spec.sd_tables:
        lines.append(f"var tbl_sd_{tn}")
    for tn, cn in spec.col_universe:
        s = _col_suf(tn, cn)
        lines.append(f"var col_ex_{s}")
        lines.append(f"var col_nn_{s}")
        lines.append(f"var col_def_{s}")
        lines.append(f"var col_uq_{s}")
        lines.append(f"var col_null_{s}")
        lines.append(f"var col_chknn_{s}")
        lines.append(f"var col_chkval_{s}")
    for k in range(len(spec.fk_universe)):
        lines.append(f"var fk_act_{k}")
        lines.append(f"var fk_val_{k}")

    # Initial state
    lines.append("init mig_pc==0")
    if has_rb_var:
        lines.append("init prev_rel==rel_none")
    for pol in ALL_POLICIES:
        lines.append(f"init not {POLICY_TO_ERR[pol]}")
    for r in spec.releases:
        if r.name == spec.initial_release:
            lines.append(f"init rel_active_{r.name}")
        else:
            lines.append(f"init not rel_active_{r.name}")
    for tn in spec.sd_tables:
        lines.append(f"init not tbl_sd_{tn}")
    for tn, cn in spec.col_universe:
        s = _col_suf(tn, cn)
        ic = spec.init_col_map.get((tn, cn))
        if ic is None:
            lines.append(f"init not col_ex_{s}")
            lines.append(f"init not col_nn_{s}")
            lines.append(f"init not col_def_{s}")
            lines.append(f"init not col_uq_{s}")
            lines.append(f"init not col_null_{s}")
        else:
            lines.append(f"init col_ex_{s}")
            lines.append(f"init col_nn_{s}" if ic.is_nn else f"init not col_nn_{s}")
            lines.append(f"init col_def_{s}" if ic.has_def else f"init not col_def_{s}")
            lines.append(f"init col_uq_{s}" if ic.is_uq else f"init not col_uq_{s}")
            has_init_null = (not ic.is_nn) and (not ic.has_def)
            lines.append(f"init col_null_{s}" if has_init_null else f"init not col_null_{s}")
        lines.append(f"init not col_chknn_{s}")
        lines.append(f"init not col_chkval_{s}")
    for k in range(len(spec.fk_universe)):
        if k in spec.init_fk_indices:
            lines.append(f"init fk_act_{k}")
            lines.append(f"init fk_val_{k}")
        else:
            lines.append(f"init not fk_act_{k}")
            lines.append(f"init not fk_val_{k}")

    # Assumptions
    for conj in spec.assumes:
        expr = " and ".join(_xry_assume_atom(a, spec.fk_universe) for a in conj)
        lines.append(f"rule {expr}")

    # Actions
    action_lines: list[str] = []

    for idx, step in enumerate(spec.steps):
        guard = f"mig_pc=={idx}"
        eff: list[str] = [f"next.mig_pc=={idx + 1}"]
        op = step.op

        if op == "add_column":
            s = _col_suf(step.table, step.col)
            ex = f"col_ex_{s}"
            eff.append(_iff("err_rw", f"err_rw or {ex}"))
            if step.is_nn and not step.has_def:
                eff.append(_iff("err_null_constraint", f"err_null_constraint or not {ex}"))
            if step.is_uq:
                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or not {ex}"))
            eff.append(f"next.col_ex_{s}")
            eff.append(_iff(f"col_nn_{s}", _ite_const(ex, f"col_nn_{s}", step.is_nn)))
            eff.append(_iff(f"col_def_{s}", _ite_const(ex, f"col_def_{s}", step.has_def)))
            eff.append(_iff(f"col_uq_{s}", _ite_const(ex, f"col_uq_{s}", step.is_uq)))
            init_null_on_add = not step.has_def
            eff.append(_iff(f"col_null_{s}", _ite_const(ex, f"col_null_{s}", init_null_on_add)))
            eff.append(_iff(f"col_chknn_{s}", _ite_const(ex, f"col_chknn_{s}", False)))
            eff.append(_iff(f"col_chkval_{s}", _ite_const(ex, f"col_chkval_{s}", False)))

        elif op == "drop_column":
            s = _col_suf(step.table, step.col)
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))
            parent_fks = [k for k, e in enumerate(spec.fk_universe) if (e.pt, e.pc) == (step.table, step.col)]
            if parent_fks:
                eff.append(_iff("err_fk_integrity", "err_fk_integrity or " + _disj([f"fk_act_{k}" for k in parent_fks])))
            for attr in ("col_ex", "col_nn", "col_def", "col_uq", "col_null", "col_chknn", "col_chkval"):
                eff.append(f"not next.{attr}_{s}")
            for k, e in enumerate(spec.fk_universe):
                if (e.ct, e.fkc) == (step.table, step.col):
                    eff.append(f"not next.fk_act_{k}")
                    eff.append(f"not next.fk_val_{k}")

        elif op == "rename_column":
            s_old = _col_suf(step.table, step.col)
            s_new = _col_suf(step.table, step.new_col)
            ok = f"(col_ex_{s_old} and not col_ex_{s_new})"
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s_old} or col_ex_{s_new}"))
            parent_fks = [k for k, e in enumerate(spec.fk_universe) if (e.pt, e.pc) == (step.table, step.col)]
            if parent_fks:
                fk_ref = _disj([f"fk_act_{k}" for k in parent_fks])
                eff.append(_iff("err_fk_integrity", f"err_fk_integrity or ({ok} and {fk_ref})"))
            eff.append(_iff(f"col_ex_{s_old}", f"not {ok} and col_ex_{s_old}"))
            eff.append(_iff(f"col_ex_{s_new}", f"{ok} or col_ex_{s_new}"))
            for attr in ("col_nn", "col_def", "col_uq", "col_null", "col_chknn", "col_chkval"):
                eff.append(_iff(f"{attr}_{s_old}", f"not {ok} and {attr}_{s_old}"))
                eff.append(_iff(f"{attr}_{s_new}", f"({ok} and {attr}_{s_old}) or (not {ok} and {attr}_{s_new})"))
            fk_src_for_new: dict[int, int] = {}
            for k_old, e in enumerate(spec.fk_universe):
                if (e.ct, e.fkc) == (step.table, step.col):
                    k_new = spec.fk_universe.index(FKEdge(step.table, step.new_col, e.pt, e.pc, e.on_delete))
                    fk_src_for_new[k_new] = k_old
            for k, e in enumerate(spec.fk_universe):
                if k in fk_src_for_new:
                    k_old = fk_src_for_new[k]
                    eff.append(_iff(f"fk_act_{k}", f"({ok} and fk_act_{k_old}) or (not {ok} and fk_act_{k})"))
                    eff.append(_iff(f"fk_val_{k}", f"({ok} and fk_val_{k_old}) or (not {ok} and fk_val_{k})"))
                elif (e.ct, e.fkc) in ((step.table, step.col), (step.table, step.new_col)):
                    eff.append(_iff(f"fk_act_{k}", f"not {ok} and fk_act_{k}"))
                    eff.append(_iff(f"fk_val_{k}", f"not {ok} and fk_val_{k}"))

        elif op == "backfill":
            s = _col_suf(step.table, step.col)
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))
            eff.append(_iff(f"col_null_{s}", f"not col_ex_{s} and col_null_{s}"))

        elif op == "set_default":
            s = _col_suf(step.table, step.col)
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))
            eff.append(_iff(f"col_def_{s}", f"col_def_{s} or col_ex_{s}"))

        elif op == "drop_default":
            s = _col_suf(step.table, step.col)
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))
            eff.append(_iff(f"col_def_{s}", f"not col_ex_{s} and col_def_{s}"))

        elif op == "add_check_not_null":
            s = _col_suf(step.table, step.col)
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))
            eff.append(_iff(f"col_chknn_{s}", f"col_chknn_{s} or col_ex_{s}"))
            if step.not_valid:
                eff.append(_iff(f"col_chkval_{s}", f"not col_ex_{s} and col_chkval_{s}"))
            else:
                eff.append(_iff("err_null_constraint", f"err_null_constraint or (col_ex_{s} and col_null_{s})"))
                eff.append(
                    _iff(f"col_chkval_{s}", f"(col_ex_{s} and not col_null_{s}) or (not col_ex_{s} and col_chkval_{s})")
                )
                if spec.dialect == "postgres":
                    eff.append(_iff("err_blocking_lock", f"err_blocking_lock or col_ex_{s}"))

        elif op == "validate_check":
            s = _col_suf(step.table, step.col)
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))
            eff.append(
                _iff(
                    "err_null_constraint",
                    f"err_null_constraint or (col_ex_{s} and (not col_chknn_{s} or col_null_{s}))",
                )
            )
            eff.append(_iff(f"col_chkval_{s}", f"col_chkval_{s} or (col_ex_{s} and col_chknn_{s} and not col_null_{s})"))

        elif op == "set_not_null":
            s = _col_suf(step.table, step.col)
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))
            eff.append(_iff("err_null_constraint", f"err_null_constraint or (col_ex_{s} and col_null_{s})"))
            eff.append(_iff(f"col_nn_{s}", f"col_nn_{s} or (col_ex_{s} and not col_null_{s})"))
            if spec.dialect == "postgres":
                pg_lock_cond = f"(col_ex_{s} and not (col_chknn_{s} and col_chkval_{s}))"
                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or {pg_lock_cond}"))
            elif spec.dialect == "mysql" and not step.lock_none:
                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or col_ex_{s}"))

        elif op == "drop_not_null":
            s = _col_suf(step.table, step.col)
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))
            eff.append(_iff(f"col_nn_{s}", f"not col_ex_{s} and col_nn_{s}"))
            eff.append(_iff(f"col_chknn_{s}", f"not col_ex_{s} and col_chknn_{s}"))
            eff.append(_iff(f"col_chkval_{s}", f"not col_ex_{s} and col_chkval_{s}"))

        elif op == "create_index":
            s = _col_suf(step.table, step.col)
            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))
            if step.is_uq:
                eff.append(_iff(f"col_uq_{s}", f"col_uq_{s} or col_ex_{s}"))
            if spec.dialect == "postgres" and not step.concurrently:
                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or col_ex_{s}"))
            elif spec.dialect == "mysql" and not step.lock_none:
                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or col_ex_{s}"))

        elif op == "add_fk":
            edge = FKEdge(step.table, step.col, step.parent_table, step.parent_col, step.on_delete)
            k0 = spec.fk_universe.index(edge)
            sc = _col_suf(step.table, step.col)
            sp = _col_suf(step.parent_table, step.parent_col)
            fk_ok = f"(col_ex_{sc} and col_ex_{sp} and col_uq_{sp})"
            eff.append(_iff("err_fk_integrity", f"err_fk_integrity or not {fk_ok}"))
            eff.append(f"next.fk_act_{k0}")
            eff.append(f"not next.fk_val_{k0}" if step.not_valid else f"next.fk_val_{k0}")
            for k, e in enumerate(spec.fk_universe):
                if (e.ct, e.fkc) == (step.table, step.col) and k != k0:
                    eff.append(f"not next.fk_act_{k}")
                    eff.append(f"not next.fk_val_{k}")
            if spec.dialect == "postgres" and not step.not_valid:
                eff.append("next.err_blocking_lock")
            elif spec.dialect == "mysql":
                eff.append("next.err_blocking_lock")

        elif op == "validate_fk":
            c_fks = [k for k, e in enumerate(spec.fk_universe) if (e.ct, e.fkc) == (step.table, step.col)]
            if not c_fks:
                eff.append("next.err_fk_integrity")
            else:
                none_act = " and ".join(f"not fk_act_{k}" for k in c_fks)
                eff.append(_iff("err_fk_integrity", f"err_fk_integrity or ({none_act})"))
                for k in c_fks:
                    eff.append(_iff(f"fk_val_{k}", f"fk_val_{k} or fk_act_{k}"))

        elif op == "drop_fk":
            for k, e in enumerate(spec.fk_universe):
                if (e.ct, e.fkc) == (step.table, step.col):
                    eff.append(f"not next.fk_act_{k}")
                    eff.append(f"not next.fk_val_{k}")

        elif op == "start_deploy":
            guard = f"mig_pc=={idx} and rel_active_{step.r1}"
            eff.append(f"next.rel_active_{step.r2}")
            if has_rb_var:
                eff.append(f"next.prev_rel==rel_{step.r1}")

        elif op == "complete_deploy":
            guard = f"mig_pc=={idx} and rel_active_{step.r1} and rel_active_{step.r2}"
            eff.append(f"not next.rel_active_{step.r1}")

        action_lines.append(f"action act_mig_{idx}: {guard} => " + " and ".join(eff))

    # Concurrent application traffic actions
    sd_table_set = set(spec.sd_tables)
    for r in spec.releases:
        r_guard = f"rel_active_{r.name}"

        # app_read_<r>
        read_eff: list[str] = []
        miss_reads = [f"not col_ex_{_col_suf(tn, cn)}" for tn, cn in r.reads]
        if miss_reads:
            read_eff.append(_iff("err_rw", "err_rw or " + _disj(miss_reads)))
        read_set = set(r.reads)
        read_tables: list[str] = []
        for tn, _cn in r.reads:
            if tn not in read_tables:
                read_tables.append(tn)
        sd_orphan_terms: list[str] = []
        for tn in read_tables:
            for k, e in enumerate(spec.fk_universe):
                if e.ct == tn and e.pt in sd_table_set:
                    pt_sd = spec.table_by_name[e.pt].soft_delete_col
                    if pt_sd is None or (e.pt, pt_sd) not in read_set:
                        sd_orphan_terms.append(f"(fk_act_{k} and tbl_sd_{e.pt})")
        if sd_orphan_terms:
            read_eff.append(_iff("err_soft_delete", "err_soft_delete or " + _disj(sd_orphan_terms)))
        action_lines.append(
            f"action act_read_{r.name}: {r_guard} => " + (" and ".join(read_eff) if read_eff else "true")
        )

        # app_write_<r>
        write_eff: list[str] = []
        write_set = set(r.writes)
        written_tables: list[str] = []
        for tn, _cn in r.writes:
            if tn not in written_tables:
                written_tables.append(tn)
        write_rw_bad: list[str] = [f"not col_ex_{_col_suf(tn, cn)}" for tn, cn in r.writes]
        for tn in written_tables:
            for ut, uc in spec.col_universe:
                if ut == tn and (ut, uc) not in write_set:
                    s = _col_suf(ut, uc)
                    unwritten_nn = f"(col_ex_{s} and (col_nn_{s} or col_chknn_{s}) and not col_def_{s})"
                    write_rw_bad.append(unwritten_nn)
                    null_reintro = f"(col_ex_{s} and not col_def_{s} and not col_nn_{s} and not col_chknn_{s})"
                    write_eff.append(_iff(f"col_null_{s}", f"col_null_{s} or {null_reintro}"))
        if write_rw_bad:
            write_eff.insert(0, _iff("err_rw", "err_rw or " + _disj(write_rw_bad)))
        action_lines.append(
            f"action act_write_{r.name}: {r_guard} => " + (" and ".join(write_eff) if write_eff else "true")
        )

        # app_soft_delete_<r>_<t>
        for tn in r.soft_deletes:
            act_sd_name = f"act_sdel_{len(r.name)}_{r.name}__{tn}"
            sd_col = spec.table_by_name[tn].soft_delete_col
            if sd_col is None:
                sd_eff = ["next.err_rw"]
            else:
                s_sd = _col_suf(tn, sd_col)
                sd_eff = [
                    _iff("err_rw", f"err_rw or not col_ex_{s_sd}"),
                    _iff(f"tbl_sd_{tn}", f"tbl_sd_{tn} or col_ex_{s_sd}"),
                ]
                casc_fks = [k for k, e in enumerate(spec.fk_universe) if e.pt == tn and e.on_delete == "cascade"]
                if casc_fks:
                    casc_disj = _disj([f"fk_act_{k}" for k in casc_fks])
                    sd_eff.append(_iff("err_soft_delete", f"err_soft_delete or (col_ex_{s_sd} and {casc_disj})"))
            action_lines.append(f"action {act_sd_name}: {r_guard} => " + " and ".join(sd_eff))

        # app_hard_delete_<r>_<t>
        for tn in r.hard_deletes:
            act_hd_name = f"act_hdel_{len(r.name)}_{r.name}__{tn}"
            hd_eff: list[str] = []
            hd_bad: list[str] = []
            set_null_by_col: dict[tuple[str, str], list[int]] = {}
            for k, e in enumerate(spec.fk_universe):
                if e.pt != tn:
                    continue
                if e.on_delete == "restrict":
                    hd_bad.append(f"fk_act_{k}")
                elif e.on_delete == "set_null":
                    sfk = _col_suf(e.ct, e.fkc)
                    hd_bad.append(f"(fk_act_{k} and (col_nn_{sfk} or col_chknn_{sfk}))")
                    set_null_by_col.setdefault((e.ct, e.fkc), []).append(k)
            if hd_bad:
                hd_eff.append(_iff("err_fk_integrity", "err_fk_integrity or " + _disj(hd_bad)))
            for (ct, fkc), ks in set_null_by_col.items():
                sfk = _col_suf(ct, fkc)
                act_any = _disj([f"fk_act_{k}" for k in ks])
                hd_eff.append(
                    _iff(
                        f"col_null_{sfk}",
                        f"col_null_{sfk} or ({act_any} and col_ex_{sfk} and not col_nn_{sfk} and not col_chknn_{sfk})",
                    )
                )
            action_lines.append(
                f"action {act_hd_name}: {r_guard} => " + (" and ".join(hd_eff) if hd_eff else "true")
            )

    if has_rb_var:
        rb_eff = [_iff(f"rel_active_{r.name}", f"prev_rel==rel_{r.name}") for r in spec.releases]
        rb_eff.append("next.prev_rel==rel_none")
        action_lines.append("action act_rollback: mig_pc > 0 and prev_rel!=rel_none => " + " and ".join(rb_eff))

    if action_lines:
        lines.extend(action_lines)
    else:
        lines.append("trans false")

    for pol in spec.checks:
        lines.append(f"forbid {POLICY_TO_ERR[pol]}")

    return "\n".join(lines) + "\n"
