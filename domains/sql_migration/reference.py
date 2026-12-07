"""Independent explicit-state BFS oracle and 1-step symbolic semantics for `.sqlm`.

Implemented from scratch directly from `spec.md` using a pure character-by-character
scanner and recursive-descent parser (zero regular expressions, zero compiler imports).
"""
from __future__ import annotations

import collections
import difflib

SUPPORTED_DIALECTS = ("postgres", "mysql")
ALL_POLICIES = (
    "read_write_safety",
    "backfill_safety",
    "zero_downtime_lock",
    "fk_integrity",
    "soft_delete_integrity",
)
POLICY_ERR_VAR = {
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

_TOP_KWS = (
    "dialect",
    "horizon",
    "table",
    "release",
    "initial_release",
    "migration",
    "assume",
    "check",
)
_COL_MOD_KWS = ("pk", "not_null", "nullable", "default", "unique", "soft_delete")
_ADD_MOD_KWS = ("nullable", "not_null", "default", "unique")
_OD_KWS = ("cascade", "restrict", "set_null")
_MIG_STMT_KWS = (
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
_ASSUME_COL_KWS = (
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

SEMANTIC_MUTANTS: dict[str, str] = {
    "M01-ignore-missing-read-col": "app_read ignores missing columns (`not col_exists`)",
    "M02-ignore-missing-write-col": "app_write ignores missing columns listed in `writes`",
    "M03-ignore-write-unwritten-nn": "app_write ignores unwritten NOT NULL / CHECK NOT NULL columns without default",
    "M04-write-no-reintroduce-null": "app_write fails to set `has_null = true` on unwritten nullable columns without default",
    "M05-write-default-ignored": "app_write ignores `default` on unwritten NOT NULL columns",
    "M06-add-col-no-initial-null": "add_column nullable without default sets `has_null = false` instead of `true`",
    "M07-add-col-nn-no-def-allow": "add_column `not_null` without `default` omits `err_null_constraint`",
    "M08-drop-col-ignore-parent-fk": "drop_column ignores active foreign keys referencing the dropped column",
    "M09-rename-col-drop-flags": "rename_column fails to preserve `not_null`, `default`, `unique`, and `has_null` flags",
    "M10-backfill-noop": "backfill fails to clear `has_null`",
    "M11-set-default-noop": "set_default fails to set `col_def = true`",
    "M12-drop-default-noop": "drop_default fails to clear `col_def = false`",
    "M13-pg-add-check-lock-ignore": "add_check_not_null without `not_valid` on postgres omits `err_blocking_lock`",
    "M14-validate-check-ignore-null": "validate_check ignores `has_null == true`",
    "M15-set-nn-ignore-null": "set_not_null ignores `has_null == true`",
    "M16-pg-set-nn-lock-ignore": "set_not_null on postgres without validated check constraint omits `err_blocking_lock`",
    "M17-mysql-set-nn-lock-ignore": "set_not_null on mysql without `lock_none` omits `err_blocking_lock`",
    "M18-drop-nn-noop": "drop_not_null fails to clear `col_nn` and `chk_nn`",
    "M19-pg-index-lock-ignore": "create_index on postgres without `concurrently` omits `err_blocking_lock`",
    "M20-mysql-index-lock-ignore": "create_index on mysql without `lock_none` omits `err_blocking_lock`",
    "M21-create-index-uq-noop": "create_index `unique` fails to mark column unique",
    "M22-add-fk-ignore-non-unique": "add_fk ignores parent column lacking `unique`/`pk`",
    "M23-pg-add-fk-lock-ignore": "add_fk on postgres without `not_valid` omits `err_blocking_lock`",
    "M24-mysql-add-fk-lock-ignore": "add_fk on mysql omits `err_blocking_lock`",
    "M25-rolling-deploy-atomic": "start_deploy atomically deactivates old release (skips mixed-release window)",
    "M26-rollback-disabled": "disables `rollback_release` even when `allow_rollback` is declared",
    "M27-hard-del-ignore-restrict": "app_hard_delete ignores active child FK with `on_delete restrict`",
    "M28-hard-del-ignore-set-null-nn": "app_hard_delete ignores `on_delete set_null` on NOT NULL child column",
    "M29-soft-del-ignore-cascade-fk": "app_soft_delete ignores active child FK with `on_delete cascade`",
    "M30-read-ignore-soft-del-orphan": "app_read ignores reading child of soft-deleted parent without parent soft_delete filter",
    "M31-assume-drop": "ignores `assume` constraints completely",
    "M32-horizon-short": "reduces effective `horizon` by 1",
    "M33-rename-col-clear-child-fk": "rename_column clears active child foreign keys instead of preserving them",
    "M34-add-col-unique-lock-ignore": "add_column `unique` omits `err_blocking_lock`",
}


def _hint(word: str, pool_iter) -> str:
    opts = sorted(set(pool_iter))
    if not opts:
        return ""
    found = difflib.get_close_matches(word, opts, n=1, cutoff=0.6)
    return f" (did you mean {found[0]!r}?)" if found else ""


def _is_alpha_or_us(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ch == "_"


def _is_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def _is_alnum_or_us(ch: str) -> bool:
    return _is_alpha_or_us(ch) or _is_digit(ch)


def _scan_tokens(text: str) -> list[tuple[str, object, int]]:
    """Character-level lexer without regular expressions."""
    out: list[tuple[str, object, int]] = []
    single_map = {
        "{": "LBRACE",
        "}": "RBRACE",
        "[": "LBRACK",
        "]": "RBRACK",
        "(": "LPAREN",
        ")": "RPAREN",
        ",": "COMMA",
        ":": "COLON",
        ".": "DOT",
        "!": "BANG",
        ";": "SEMI",
    }
    for ln, raw in enumerate(text.split("\n"), start=1):
        if raw.endswith("\r"):
            raw = raw[:-1]
        for ch in raw:
            code = ord(ch)
            if (code < 32 and ch != "\t") or ch in "\x7f\x85\u2028\u2029":
                raise ValueError(f"line {ln}: disallowed control character U+{code:04X}")
        n = len(raw)
        i = 0
        line_has_tokens = False
        while i < n:
            ch = raw[i]
            if ch == " " or ch == "\t":
                i += 1
                continue
            if ch == "#":
                break
            if ch == "-":
                if i + 1 < n and raw[i + 1] == "-":
                    break
                if i + 1 < n and raw[i + 1] == ">":
                    out.append(("ARROW", "->", ln))
                    line_has_tokens = True
                    i += 2
                    continue
                raise ValueError(f"line {ln}: unexpected '-'")
            if ch in single_map:
                out.append((single_map[ch], ch, ln))
                line_has_tokens = True
                i += 1
                continue
            if _is_digit(ch):
                j = i + 1
                while j < n and _is_digit(raw[j]):
                    j += 1
                num_s = raw[i:j]
                if len(num_s) > 1 and num_s[0] == "0":
                    raise ValueError(f"line {ln}: leading zeros in integer {num_s!r}")
                out.append(("INT", int(num_s), ln))
                line_has_tokens = True
                i = j
                continue
            if _is_alpha_or_us(ch):
                j = i + 1
                while j < n and _is_alnum_or_us(raw[j]):
                    j += 1
                out.append(("IDENT", raw[i:j], ln))
                line_has_tokens = True
                i = j
                continue
            raise ValueError(f"line {ln}: unexpected character {ch!r}")
        if line_has_tokens:
            out.append(("NL", "\n", ln))
    return out


class _Cursor:
    def __init__(self, toks: list[tuple[str, object, int]]):
        self.toks = toks
        self.idx = 0

    def cur_line(self) -> int:
        if self.idx < len(self.toks):
            return self.toks[self.idx][2]
        return self.toks[-1][2] if self.toks else 1

    def peek(self) -> tuple[str, object, int] | None:
        return self.toks[self.idx] if self.idx < len(self.toks) else None

    def pop(self) -> tuple[str, object, int]:
        t = self.peek()
        if t is None:
            raise ValueError(f"line {self.cur_line()}: unexpected end of input")
        self.idx += 1
        return t

    def skip_nl(self) -> None:
        while self.idx < len(self.toks) and self.toks[self.idx][0] == "NL":
            self.idx += 1

    def skip_delim(self) -> None:
        while self.idx < len(self.toks) and self.toks[self.idx][0] in ("NL", "SEMI"):
            self.idx += 1

    def is_end(self) -> bool:
        t = self.peek()
        return t is None or t[0] in ("NL", "SEMI", "RBRACE")

    def consume_end(self) -> None:
        t = self.peek()
        if t is None:
            return
        if t[0] in ("NL", "SEMI"):
            self.idx += 1
            return
        if t[0] == "RBRACE":
            return
        raise ValueError(f"line {t[2]}: unexpected trailing token {t[1]!r}")

    def req_kind(self, kind: str, desc: str) -> tuple[object, int]:
        t = self.pop()
        if t[0] != kind:
            raise ValueError(f"line {t[2]}: expected {desc}, got {t[1]!r}")
        return t[1], t[2]

    def req_ident(self, desc: str) -> tuple[str, int]:
        t = self.pop()
        if t[0] != "IDENT":
            raise ValueError(f"line {t[2]}: expected {desc} identifier, got {t[1]!r}")
        return str(t[1]), t[2]

    def req_int(self, desc: str) -> tuple[int, int]:
        t = self.pop()
        if t[0] != "INT":
            raise ValueError(f"line {t[2]}: expected {desc} integer, got {t[1]!r}")
        return int(t[1]), t[2]

    def req_dotted(self, desc: str) -> tuple[str, str, int]:
        tn, ln = self.req_ident(desc + " table")
        self.req_kind("DOT", "'.'")
        cn, _ = self.req_ident(desc + " column")
        return tn, cn, ln


def _parse_mig_item(cur: _Cursor, op: str, ln: int) -> list[tuple[int, dict]]:
    if op == "add_column":
        tn, cn, _ = cur.req_dotted(op)
        mods: set[str] = set()
        while not cur.is_end():
            m, mln = cur.req_ident("add_column modifier")
            if m not in _ADD_MOD_KWS:
                raise ValueError(f"line {mln}: unknown add_column modifier {m!r}" + _hint(m, _ADD_MOD_KWS))
            if m in mods:
                raise ValueError(f"line {mln}: duplicate add_column modifier {m!r}")
            mods.add(m)
        if "nullable" in mods and "not_null" in mods:
            raise ValueError(f"line {ln}: add_column cannot combine `nullable` and `not_null`")
        return [
            (
                ln,
                {
                    "op": "add_column",
                    "t": tn,
                    "c": cn,
                    "nn": "not_null" in mods,
                    "def": "default" in mods,
                    "uq": "unique" in mods,
                },
            )
        ]

    if op in (
        "drop_column",
        "backfill",
        "set_default",
        "drop_default",
        "validate_check",
        "drop_not_null",
        "validate_fk",
        "drop_fk",
    ):
        tn, cn, _ = cur.req_dotted(op)
        return [(ln, {"op": op, "t": tn, "c": cn})]

    if op == "rename_column":
        tn, old_c, _ = cur.req_dotted(op)
        cur.req_kind("ARROW", "'->'")
        first_rhs, rln = cur.req_ident("target column")
        nxt = cur.peek()
        if nxt is not None and nxt[0] == "DOT":
            cur.pop()
            new_c, _ = cur.req_ident("target column")
            if first_rhs != tn:
                raise ValueError(f"line {rln}: rename_column target table {first_rhs!r} must match {tn!r}")
        else:
            new_c = first_rhs
        if old_c == new_c:
            raise ValueError(f"line {rln}: rename_column requires distinct column names ({old_c!r})")
        return [(ln, {"op": "rename_column", "t": tn, "c": old_c, "new_c": new_c})]

    if op == "add_check_not_null":
        tn, cn, _ = cur.req_dotted(op)
        nv = False
        if not cur.is_end():
            m, mln = cur.req_ident("not_valid")
            if m != "not_valid":
                raise ValueError(f"line {mln}: expected `not_valid`, got {m!r}")
            nv = True
        return [(ln, {"op": "add_check_not_null", "t": tn, "c": cn, "not_valid": nv})]

    if op == "set_not_null":
        tn, cn, _ = cur.req_dotted(op)
        lnone = False
        if not cur.is_end():
            m, mln = cur.req_ident("lock_none")
            if m != "lock_none":
                raise ValueError(f"line {mln}: expected `lock_none`, got {m!r}")
            lnone = True
        return [(ln, {"op": "set_not_null", "t": tn, "c": cn, "lock_none": lnone})]

    if op == "create_index":
        tn, cn, _ = cur.req_dotted(op)
        ci_mods: set[str] = set()
        ci_allowed = ("unique", "concurrently", "lock_none")
        while not cur.is_end():
            m, mln = cur.req_ident("create_index modifier")
            if m not in ci_allowed:
                raise ValueError(f"line {mln}: unknown create_index modifier {m!r}" + _hint(m, ci_allowed))
            if m in ci_mods:
                raise ValueError(f"line {mln}: duplicate create_index modifier {m!r}")
            ci_mods.add(m)
        return [
            (
                ln,
                {
                    "op": "create_index",
                    "t": tn,
                    "c": cn,
                    "uq": "unique" in ci_mods,
                    "concurrently": "concurrently" in ci_mods,
                    "lock_none": "lock_none" in ci_mods,
                },
            )
        ]

    if op == "add_fk":
        tn, cn, _ = cur.req_dotted(op)
        cur.req_kind("ARROW", "'->'")
        pt, pc, _ = cur.req_dotted("parent")
        od = "restrict"
        has_od = False
        nv = False
        lnone = False
        while not cur.is_end():
            m, mln = cur.req_ident("add_fk clause")
            if m == "on_delete":
                if has_od:
                    raise ValueError(f"line {mln}: duplicate `on_delete`")
                od_v, ovln = cur.req_ident("on_delete mode")
                if od_v not in _OD_KWS:
                    raise ValueError(f"line {ovln}: invalid on_delete mode {od_v!r}")
                od = od_v
                has_od = True
            elif m == "not_valid":
                if nv:
                    raise ValueError(f"line {mln}: duplicate `not_valid`")
                nv = True
            elif m == "lock_none":
                if lnone:
                    raise ValueError(f"line {mln}: duplicate `lock_none`")
                lnone = True
            else:
                raise ValueError(f"line {mln}: unknown add_fk clause {m!r}")
        return [
            (
                ln,
                {
                    "op": "add_fk",
                    "t": tn,
                    "c": cn,
                    "pt": pt,
                    "pc": pc,
                    "od": od,
                    "not_valid": nv,
                    "lock_none": lnone,
                },
            )
        ]

    if op in ("rolling_deploy", "start_deploy", "complete_deploy"):
        r1, _ = cur.req_ident("source release")
        cur.req_kind("ARROW", "'->'")
        r2, _ = cur.req_ident("target release")
        pk0 = cur.peek()
        if op == "rolling_deploy" and pk0 is not None and pk0[0] == "LPAREN":
            cur.pop()
            opts: dict[str, int] = {}
            while True:
                cur.skip_nl()
                pk = cur.peek()
                if pk is None:
                    raise ValueError(f"line {ln}: unclosed '(' in rolling_deploy")
                if pk[0] == "RPAREN":
                    cur.pop()
                    break
                okw, oln = cur.req_ident("deploy parameter")
                if okw not in ("pods", "min_ready"):
                    raise ValueError(f"line {oln}: unknown rolling_deploy parameter {okw!r}")
                if okw in opts:
                    raise ValueError(f"line {oln}: duplicate rolling_deploy parameter {okw!r}")
                cur.skip_nl()
                cur.req_kind("COLON", "':'")
                cur.skip_nl()
                oval, vln = cur.req_int(okw)
                if okw == "pods" and oval < 1:
                    raise ValueError(f"line {vln}: pods must be >= 1")
                opts[okw] = oval
                cur.skip_nl()
                nxt = cur.peek()
                if nxt is not None and nxt[0] == "COMMA":
                    cur.pop()
            if "pods" in opts and "min_ready" in opts and opts["min_ready"] > opts["pods"]:
                raise ValueError(f"line {ln}: min_ready cannot exceed pods")
        if op == "rolling_deploy":
            return [
                (ln, {"op": "start_deploy", "r1": r1, "r2": r2}),
                (ln, {"op": "complete_deploy", "r1": r1, "r2": r2}),
            ]
        return [(ln, {"op": op, "r1": r1, "r2": r2})]

    raise ValueError(f"line {ln}: unsupported migration statement {op!r}")


def _parse_program(text: str) -> dict:
    cur = _Cursor(_scan_tokens(text))

    dialect = "postgres"
    seen_dialect = False
    horizon: int | None = None
    horizon_ln = 0
    seen_horizon = False

    raw_tables: list[tuple[int, str, list[dict], list[tuple[int, str]], list[tuple[int, tuple[str, str, str, str, str]]]]] = []
    seen_tables: set[str] = set()

    raw_releases: list[tuple[int, str, list[tuple[int, str, str]], list[tuple[int, str, str]], list[tuple[int, str]], list[tuple[int, str]]]] = []
    seen_releases: set[str] = set()

    init_rel: str | None = None
    init_rel_ln = 0
    seen_init_rel = False

    seen_mig = False
    allow_rollback = False
    raw_steps: list[tuple[int, dict]] = []

    raw_assumes: list[list[tuple[int, dict]]] = []
    raw_checks: list[tuple[int, str]] = []

    cur.skip_delim()
    while cur.peek() is not None:
        kw, ln = cur.req_ident("directive")
        if kw == "dialect":
            if seen_dialect:
                raise ValueError(f"line {ln}: duplicate `dialect`")
            dv, dln = cur.req_ident("dialect")
            if dv not in SUPPORTED_DIALECTS:
                raise ValueError(f"line {dln}: unknown dialect {dv!r}")
            dialect = dv
            seen_dialect = True
            cur.consume_end()
        elif kw == "horizon":
            if seen_horizon:
                raise ValueError(f"line {ln}: duplicate `horizon`")
            hv, hln = cur.req_int("horizon")
            if hv < 0 or hv > MAX_HORIZON:
                raise ValueError(f"line {hln}: horizon must be in 0..{MAX_HORIZON}")
            horizon = hv
            horizon_ln = hln
            seen_horizon = True
            cur.consume_end()
        elif kw == "table":
            tn, tln = cur.req_ident("table")
            if tn in seen_tables:
                raise ValueError(f"line {tln}: duplicate table {tn!r}")
            if len(raw_tables) >= MAX_TABLES:
                raise ValueError(f"line {tln}: maximum {MAX_TABLES} tables exceeded")
            seen_tables.add(tn)
            cur.skip_nl()
            cur.req_kind("LBRACE", "'{'")
            cols: list[dict] = []
            cnames: set[str] = set()
            sd_dirs: list[tuple[int, str]] = []
            fks: list[tuple[int, tuple[str, str, str, str, str]]] = []
            fk_cols: set[str] = set()

            cur.skip_delim()
            while True:
                pk = cur.peek()
                if pk is None:
                    raise ValueError(f"line {tln}: unclosed table {tn!r}")
                if pk[0] == "RBRACE":
                    cur.pop()
                    break
                tkw, kln = cur.req_ident("table item")
                if tkw == "col":
                    cn, cln = cur.req_ident("column")
                    if cn in cnames:
                        raise ValueError(f"line {cln}: duplicate column {cn!r} in {tn!r}")
                    if len(cols) >= MAX_COLS_PER_TABLE:
                        raise ValueError(f"line {cln}: table {tn!r} exceeds {MAX_COLS_PER_TABLE} columns")
                    mods: set[str] = set()
                    while not cur.is_end():
                        m, mln = cur.req_ident("column modifier")
                        if m not in _COL_MOD_KWS:
                            raise ValueError(f"line {mln}: unknown column modifier {m!r}" + _hint(m, _COL_MOD_KWS))
                        if m in mods:
                            raise ValueError(f"line {mln}: duplicate modifier {m!r}")
                        mods.add(m)
                    if "not_null" in mods and "nullable" in mods:
                        raise ValueError(f"line {cln}: conflicting `not_null` and `nullable`")
                    if "pk" in mods and "nullable" in mods:
                        raise ValueError(f"line {cln}: `pk` column cannot be `nullable`")
                    is_pk = "pk" in mods
                    cols.append(
                        {
                            "name": cn,
                            "pk": is_pk,
                            "nn": is_pk or ("not_null" in mods),
                            "def": "default" in mods,
                            "uq": is_pk or ("unique" in mods),
                            "sd": "soft_delete" in mods,
                        }
                    )
                    cnames.add(cn)
                    cur.consume_end()
                elif tkw == "soft_delete":
                    sdc, sln = cur.req_ident("soft_delete column")
                    sd_dirs.append((sln, sdc))
                    cur.consume_end()
                elif tkw == "fk":
                    fkc, fln = cur.req_ident("fk column")
                    cur.req_kind("ARROW", "'->'")
                    pt, pc, _ = cur.req_dotted("parent")
                    od = "restrict"
                    if not cur.is_end():
                        okw, oln = cur.req_ident("on_delete")
                        if okw != "on_delete":
                            raise ValueError(f"line {oln}: expected `on_delete`, got {okw!r}")
                        odv, ovln = cur.req_ident("on_delete mode")
                        if odv not in _OD_KWS:
                            raise ValueError(f"line {ovln}: unknown on_delete mode {odv!r}")
                        od = odv
                    if fkc in fk_cols:
                        raise ValueError(f"line {fln}: duplicate fk on {tn}.{fkc}")
                    fk_cols.add(fkc)
                    fks.append((fln, (tn, fkc, pt, pc, od)))
                    cur.consume_end()
                else:
                    raise ValueError(f"line {kln}: unknown table item {tkw!r}")
                cur.skip_delim()
            if not cols:
                raise ValueError(f"line {tln}: table {tn!r} needs at least 1 column")
            raw_tables.append((tln, tn, cols, sd_dirs, fks))
            cur.consume_end()
        elif kw == "release":
            rn, rln = cur.req_ident("release")
            if rn in seen_releases:
                raise ValueError(f"line {rln}: duplicate release {rn!r}")
            if len(raw_releases) >= MAX_RELEASES:
                raise ValueError(f"line {rln}: maximum {MAX_RELEASES} releases exceeded")
            seen_releases.add(rn)
            cur.skip_nl()
            cur.req_kind("LBRACE", "'{'")
            fseen: set[str] = set()
            rds: list[tuple[int, str, str]] = []
            wrs: list[tuple[int, str, str]] = []
            sds: list[tuple[int, str]] = []
            hds: list[tuple[int, str]] = []
            cur.skip_delim()
            while True:
                pk = cur.peek()
                if pk is None:
                    raise ValueError(f"line {rln}: unclosed release {rn!r}")
                if pk[0] == "RBRACE":
                    cur.pop()
                    break
                fkw, fln = cur.req_ident("release field")
                if fkw not in ("reads", "writes", "soft_deletes", "hard_deletes"):
                    raise ValueError(f"line {fln}: unknown release field {fkw!r}")
                if fkw in fseen:
                    raise ValueError(f"line {fln}: duplicate `{fkw}` in release {rn!r}")
                fseen.add(fkw)
                cur.skip_nl()
                cur.req_kind("COLON", "':'")
                cur.skip_nl()
                cur.req_kind("LBRACK", "'['")
                if fkw in ("reads", "writes"):
                    dest = rds if fkw == "reads" else wrs
                    seen_p: set[tuple[str, str]] = set()
                    while True:
                        cur.skip_nl()
                        p2 = cur.peek()
                        if p2 is None:
                            raise ValueError(f"line {fln}: unclosed '['")
                        if p2[0] == "RBRACK":
                            cur.pop()
                            break
                        tn, cn, cln = cur.req_dotted(fkw)
                        if (tn, cn) not in seen_p:
                            seen_p.add((tn, cn))
                            dest.append((cln, tn, cn))
                        cur.skip_nl()
                        nxt = cur.peek()
                        if nxt is not None and nxt[0] == "COMMA":
                            cur.pop()
                else:
                    dest_t = sds if fkw == "soft_deletes" else hds
                    seen_t: set[str] = set()
                    while True:
                        cur.skip_nl()
                        p2 = cur.peek()
                        if p2 is None:
                            raise ValueError(f"line {fln}: unclosed '['")
                        if p2[0] == "RBRACK":
                            cur.pop()
                            break
                        tn, tln2 = cur.req_ident(fkw)
                        if tn not in seen_t:
                            seen_t.add(tn)
                            dest_t.append((tln2, tn))
                        cur.skip_nl()
                        nxt = cur.peek()
                        if nxt is not None and nxt[0] == "COMMA":
                            cur.pop()
                cur.skip_delim()
            raw_releases.append((rln, rn, rds, wrs, sds, hds))
            cur.consume_end()
        elif kw == "initial_release":
            if seen_init_rel:
                raise ValueError(f"line {ln}: duplicate `initial_release`")
            ir, iln = cur.req_ident("initial_release")
            init_rel = ir
            init_rel_ln = iln
            seen_init_rel = True
            cur.consume_end()
        elif kw == "migration":
            if seen_mig:
                raise ValueError(f"line {ln}: duplicate `migration`")
            seen_mig = True
            cur.skip_nl()
            pk = cur.peek()
            if pk is not None and pk[0] == "IDENT":
                mkw, mln = cur.req_ident("allow_rollback")
                if mkw != "allow_rollback":
                    raise ValueError(f"line {mln}: expected `allow_rollback` or '{{', got {mkw!r}")
                allow_rollback = True
                cur.skip_nl()
            cur.req_kind("LBRACE", "'{'")
            stmt_cnt = 0
            cur.skip_delim()
            while True:
                pk = cur.peek()
                if pk is None:
                    raise ValueError(f"line {ln}: unclosed `migration` block")
                if pk[0] == "RBRACE":
                    cur.pop()
                    break
                op, oln = cur.req_ident("migration op")
                if op not in _MIG_STMT_KWS:
                    raise ValueError(f"line {oln}: unknown migration op {op!r}" + _hint(op, _MIG_STMT_KWS))
                stmt_cnt += 1
                if stmt_cnt > MAX_RAW_MIG_STMTS:
                    raise ValueError(f"line {oln}: migration exceeds {MAX_RAW_MIG_STMTS} statements")
                raw_steps.extend(_parse_mig_item(cur, op, oln))
                cur.consume_end()
                cur.skip_delim()
            cur.consume_end()
        elif kw == "assume":
            aconj: list[tuple[int, dict]] = []
            while True:
                neg = False
                pk = cur.peek()
                if pk is not None and pk[0] == "BANG":
                    cur.pop()
                    neg = True
                pred, pln = cur.req_ident("assume predicate")
                cur.req_kind("LPAREN", "'('")
                cur.skip_nl()
                if pred in _ASSUME_COL_KWS:
                    tn, cn, _ = cur.req_dotted(pred)
                    aobj = {"pred": pred, "neg": neg, "t": tn, "c": cn}
                elif pred == "active":
                    rn, _ = cur.req_ident("release")
                    aobj = {"pred": pred, "neg": neg, "r": rn}
                elif pred == "soft_deleted":
                    tn, _ = cur.req_ident("table")
                    aobj = {"pred": pred, "neg": neg, "t": tn}
                else:
                    raise ValueError(f"line {pln}: unknown assume predicate {pred!r}")
                cur.skip_nl()
                cur.req_kind("RPAREN", "')'")
                aconj.append((pln, aobj))
                nxt = cur.peek()
                if nxt is not None and nxt[0] == "IDENT" and nxt[1] == "and":
                    cur.pop()
                    cur.skip_nl()
                    continue
                break
            cur.consume_end()
            raw_assumes.append(aconj)
        elif kw == "check":
            while True:
                pol, pln = cur.req_ident("policy")
                if pol not in ALL_POLICIES:
                    raise ValueError(f"line {pln}: unknown policy {pol!r}" + _hint(pol, ALL_POLICIES))
                raw_checks.append((pln, pol))
                nxt = cur.peek()
                if nxt is not None and nxt[0] == "COMMA":
                    cur.pop()
                    cur.skip_nl()
                    continue
                break
            cur.consume_end()
        else:
            raise ValueError(f"line {ln}: unknown directive {kw!r}" + _hint(kw, _TOP_KWS))
        cur.skip_delim()

    if not raw_tables:
        raise ValueError("sql_migration: missing `table` declaration")

    t_cols: dict[str, dict[str, dict]] = {}
    t_sd_col: dict[str, str | None] = {}
    for tln, tn, cols, sd_dirs, _fks in raw_tables:
        cmap = {c["name"]: c for c in cols}
        chosen_sd: str | None = None
        for c in cols:
            if c["sd"]:
                if chosen_sd is not None and chosen_sd != c["name"]:
                    raise ValueError(f"line {tln}: multiple soft_delete columns in {tn!r}")
                chosen_sd = c["name"]
        seen_sdd: set[str] = set()
        for sln, sdc in sd_dirs:
            if sdc not in cmap:
                raise ValueError(f"line {sln}: undeclared soft_delete column {sdc!r} in {tn!r}")
            if sdc in seen_sdd:
                raise ValueError(f"line {sln}: duplicate soft_delete {sdc!r}")
            seen_sdd.add(sdc)
            if chosen_sd is not None and chosen_sd != sdc:
                raise ValueError(f"line {sln}: multiple soft_delete columns in {tn!r}")
            chosen_sd = sdc
        t_cols[tn] = cmap
        t_sd_col[tn] = chosen_sd

    table_order: list[str] = []
    col_universe: list[tuple[str, str]] = []
    init_cols: dict[tuple[str, str], dict] = {}
    fk_universe: list[tuple[str, str, str, str, str]] = []
    init_fk_set: set[int] = set()

    for _tln, tn, cols, _sd_dirs, fks in raw_tables:
        table_order.append(tn)
        for c in cols:
            pair = (tn, c["name"])
            col_universe.append(pair)
            init_cols[pair] = {
                "nn": c["nn"],
                "def": c["def"],
                "uq": c["uq"],
                "sd": c["name"] == t_sd_col[tn],
            }
        for fln, edge in fks:
            _, fkc, pt, pc, _od = edge
            if fkc not in t_cols[tn]:
                raise ValueError(f"line {fln}: undeclared fk column {tn}.{fkc}")
            if pt not in t_cols:
                raise ValueError(f"line {fln}: undeclared fk parent table {pt!r}")
            if pc not in t_cols[pt]:
                raise ValueError(f"line {fln}: undeclared fk parent column {pt}.{pc}")
            if (tn, fkc) == (pt, pc):
                raise ValueError(f"line {fln}: self-column fk {tn}.{fkc} is invalid")
            if not t_cols[pt][pc]["uq"]:
                raise ValueError(f"line {fln}: fk parent column {pt}.{pc} must be `pk` or `unique`")
            if edge not in fk_universe:
                if len(fk_universe) >= MAX_TOTAL_FKS:
                    raise ValueError(f"line {fln}: maximum {MAX_TOTAL_FKS} foreign keys exceeded")
                fk_universe.append(edge)
            init_fk_set.add(fk_universe.index(edge))

    def ensure_col(ln_ref: int, tn: str, cn: str) -> None:
        if tn not in t_cols:
            raise ValueError(f"line {ln_ref}: undeclared table {tn!r}" + _hint(tn, table_order))
        if (tn, cn) not in col_universe:
            if len(col_universe) >= MAX_TOTAL_COLS:
                raise ValueError(f"line {ln_ref}: total columns exceed maximum {MAX_TOTAL_COLS}")
            col_universe.append((tn, cn))

    releases: list[dict] = []
    rel_order: list[str] = []
    for _rln, rn, rds, wrs, sds, hds in raw_releases:
        for cln, tn, cn in rds:
            ensure_col(cln, tn, cn)
        for cln, tn, cn in wrs:
            ensure_col(cln, tn, cn)
        for tln2, tn in sds:
            if tn not in t_cols:
                raise ValueError(f"line {tln2}: undeclared table {tn!r} in soft_deletes")
        for tln2, tn in hds:
            if tn not in t_cols:
                raise ValueError(f"line {tln2}: undeclared table {tn!r} in hard_deletes")
        rel_order.append(rn)
        releases.append(
            {
                "name": rn,
                "reads": [(tn, cn) for _, tn, cn in rds],
                "writes": [(tn, cn) for _, tn, cn in wrs],
                "soft_deletes": [tn for _, tn in sds],
                "hard_deletes": [tn for _, tn in hds],
            }
        )

    rel_set = set(rel_order)
    if not releases:
        if seen_init_rel:
            raise ValueError(f"line {init_rel_ln}: initial_release requires at least 1 release")
        eff_init_rel = None
    else:
        if seen_init_rel:
            assert init_rel is not None
            if init_rel not in rel_set:
                raise ValueError(f"line {init_rel_ln}: undeclared initial_release {init_rel!r}")
            eff_init_rel = init_rel
        else:
            eff_init_rel = rel_order[0]

    steps: list[dict] = []
    step_lns: list[int] = []
    for sln, st_item in raw_steps:
        op = st_item["op"]
        if dialect == "mysql":
            if op == "create_index" and st_item["concurrently"]:
                raise ValueError(f"line {sln}: MySQL does not support `concurrently` in `create_index`")
            if op == "add_fk" and st_item["lock_none"]:
                raise ValueError(f"line {sln}: MySQL `add_fk` does not support `lock_none`")
            if op == "add_fk" and st_item["not_valid"]:
                raise ValueError(f"line {sln}: MySQL `add_fk` does not support `not_valid`")
        elif dialect == "postgres":
            if op in ("set_not_null", "create_index", "add_fk") and st_item["lock_none"]:
                raise ValueError(f"line {sln}: PostgreSQL `{op}` does not support `lock_none`")

        if op in ("start_deploy", "complete_deploy"):
            if st_item["r1"] not in rel_set:
                raise ValueError(f"line {sln}: undeclared release {st_item['r1']!r}")
            if st_item["r2"] not in rel_set:
                raise ValueError(f"line {sln}: undeclared release {st_item['r2']!r}")
            if st_item["r1"] == st_item["r2"]:
                raise ValueError(f"line {sln}: deploy releases must be distinct")
        elif op == "rename_column":
            ensure_col(sln, st_item["t"], st_item["c"])
            ensure_col(sln, st_item["t"], st_item["new_c"])
        elif op == "add_fk":
            ensure_col(sln, st_item["t"], st_item["c"])
            ensure_col(sln, st_item["pt"], st_item["pc"])
            if (st_item["t"], st_item["c"]) == (st_item["pt"], st_item["pc"]):
                raise ValueError(f"line {sln}: self-column fk {st_item['t']}.{st_item['c']} is invalid")
            edge = (st_item["t"], st_item["c"], st_item["pt"], st_item["pc"], st_item["od"])
            if edge not in fk_universe:
                if len(fk_universe) >= MAX_TOTAL_FKS:
                    raise ValueError(f"line {sln}: maximum {MAX_TOTAL_FKS} foreign keys exceeded")
                fk_universe.append(edge)
        else:
            ensure_col(sln, st_item["t"], st_item["c"])
        steps.append(st_item)
        step_lns.append(sln)

    fk_changed = True
    while fk_changed:
        fk_changed = False
        for sln, st_item in zip(step_lns, steps):
            if st_item["op"] != "rename_column":
                continue
            for e in list(fk_universe):
                if (e[0], e[1]) == (st_item["t"], st_item["c"]):
                    derived = (st_item["t"], st_item["new_c"], e[2], e[3], e[4])
                    if derived not in fk_universe:
                        if len(fk_universe) >= MAX_FK_UNIVERSE:
                            raise ValueError(f"line {sln}: maximum {MAX_FK_UNIVERSE} derived foreign keys exceeded")
                        fk_universe.append(derived)
                        fk_changed = True

    col_set = set(col_universe)
    assumes: list[list[dict]] = []
    assume_sd_t: set[str] = set()
    for conj in raw_assumes:
        items: list[dict] = []
        for aln, a in conj:
            pr = a["pred"]
            if pr in _ASSUME_COL_KWS:
                if a["t"] not in t_cols:
                    raise ValueError(f"line {aln}: undeclared table {a['t']!r} in assume")
                if (a["t"], a["c"]) not in col_set:
                    raise ValueError(f"line {aln}: unknown column {a['t']}.{a['c']} in assume")
            elif pr == "active":
                if a["r"] not in rel_set:
                    raise ValueError(f"line {aln}: undeclared release {a['r']!r} in assume")
            elif pr == "soft_deleted":
                if a["t"] not in t_cols:
                    raise ValueError(f"line {aln}: undeclared table {a['t']!r} in assume")
                assume_sd_t.add(a["t"])
            items.append(a)
        assumes.append(items)

    if not raw_checks:
        checks = list(ALL_POLICIES)
    else:
        cseen: set[str] = set()
        for cln, pol in raw_checks:
            if pol in cseen:
                raise ValueError(f"line {cln}: duplicate policy {pol!r} in check")
            cseen.add(pol)
        checks = [p for p in ALL_POLICIES if p in cseen]

    rel_sdel_set = {tn for r in releases for tn in r["soft_deletes"]}
    sd_tables = [tn for tn in table_order if t_sd_col[tn] is not None or tn in rel_sdel_set or tn in assume_sd_t]
    has_sdel_traffic = any(r["soft_deletes"] for r in releases)
    extra_post = 2 if (releases and (allow_rollback or has_sdel_traffic)) else (1 if releases else 0)
    min_horizon = len(steps) + extra_post
    if horizon is not None:
        if horizon < min_horizon:
            detail_parts: list[str] = []
            if releases:
                detail_parts.append("post-migration release traffic")
                if allow_rollback:
                    detail_parts.append("rollback")
                if has_sdel_traffic:
                    detail_parts.append("soft-delete traffic")
            extra_desc = f" plus {' + '.join(detail_parts)}" if detail_parts else ""
            raise ValueError(
                f"line {horizon_ln}: horizon {horizon} is too short for {len(steps)} migration step(s){extra_desc}: "
                f"minimum execution lower bound is {min_horizon} "
                f"(deeper interleavings may require a larger horizon, or omit `horizon` to use default {len(steps) + 4})"
            )
        eff_horizon = horizon
    else:
        eff_horizon = len(steps) + 4

    return {
        "dialect": dialect,
        "horizon": eff_horizon,
        "tables": table_order,
        "t_sd_col": t_sd_col,
        "releases": releases,
        "rel_order": rel_order,
        "initial_release": eff_init_rel,
        "allow_rollback": allow_rollback,
        "steps": steps,
        "col_universe": col_universe,
        "init_cols": init_cols,
        "fk_universe": fk_universe,
        "init_fk_set": init_fk_set,
        "sd_tables": sd_tables,
        "assumes": assumes,
        "checks": checks,
    }


def _describe_step(idx: int, step: dict) -> str:
    op = step["op"]
    if op in ("start_deploy", "complete_deploy"):
        return f"mig[{idx}]: {op} {step['r1']} -> {step['r2']}"
    if op == "rename_column":
        return f"mig[{idx}]: rename_column {step['t']}.{step['c']} -> {step['new_c']}"
    if op == "add_fk":
        return f"mig[{idx}]: add_fk {step['t']}.{step['c']} -> {step['pt']}.{step['pc']} ({step['od']})"
    return f"mig[{idx}]: {op} {step['t']}.{step['c']}"


def evaluate(text: str, mutant: str | None = None) -> dict:
    """Explicit-state BFS verification oracle for `.sqlm` programs."""
    prog = _parse_program(text)
    dialect = prog["dialect"]
    eff_horizon = prog["horizon"]
    if mutant == "M32-horizon-short":
        eff_horizon = max(0, eff_horizon - 1)

    rel_order: list[str] = prog["rel_order"]
    releases: list[dict] = prog["releases"]
    steps: list[dict] = prog["steps"]
    col_u: list[tuple[str, str]] = prog["col_universe"]
    col_idx = {pair: i for i, pair in enumerate(col_u)}
    fk_u: list[tuple[str, str, str, str, str]] = prog["fk_universe"]
    sd_tables: list[str] = prog["sd_tables"]
    sd_idx = {tn: i for i, tn in enumerate(sd_tables)}
    t_sd_col: dict[str, str | None] = prog["t_sd_col"]
    has_rb = prog["allow_rollback"] and len(releases) >= 1
    checked_err_indices = [ALL_POLICIES.index(p) for p in prog["checks"]]

    # State tuple layout:
    # (mig_pc: int, prev_rel: str, errs: tuple[bool*5], rel_act: tuple[bool*R],
    #  tbl_sd: tuple[bool*S], cols: tuple[tuple[ex, nn, def, uq, null, chknn, chkval]*C],
    #  fks: tuple[tuple[act, val]*F])
    init_errs = (False, False, False, False, False)
    init_rel_act = tuple(rn == prog["initial_release"] for rn in rel_order)
    init_tbl_sd = tuple(False for _ in sd_tables)
    init_col_list = []
    for pair in col_u:
        ic = prog["init_cols"].get(pair)
        if ic is None:
            init_col_list.append((False, False, False, False, False, False, False))
        else:
            has_n = (not ic["nn"]) and (not ic["def"])
            init_col_list.append((True, ic["nn"], ic["def"], ic["uq"], has_n, False, False))
    init_fk_list = [(k in prog["init_fk_set"], k in prog["init_fk_set"]) for k in range(len(fk_u))]

    s0 = (
        0,
        "none",
        init_errs,
        init_rel_act,
        init_tbl_sd,
        tuple(init_col_list),
        tuple(init_fk_list),
    )

    def assumes_ok(st: tuple) -> bool:
        if mutant == "M31-assume-drop":
            return True
        _, _, _, r_act, t_sd, cols_t, fks_t = st
        for conj in prog["assumes"]:
            for a in conj:
                pr = a["pred"]
                if pr == "active":
                    val = r_act[rel_order.index(a["r"])]
                elif pr == "soft_deleted":
                    val = t_sd[sd_idx[a["t"]]]
                elif pr == "fk_active":
                    val = any(fks_t[k][0] for k, e in enumerate(fk_u) if (e[0], e[1]) == (a["t"], a["c"]))
                elif pr == "fk_valid":
                    val = any(fks_t[k][1] for k, e in enumerate(fk_u) if (e[0], e[1]) == (a["t"], a["c"]))
                else:
                    c_tup = cols_t[col_idx[(a["t"], a["c"])]]
                    slot = {
                        "col_exists": 0,
                        "not_null": 1,
                        "has_default": 2,
                        "is_unique": 3,
                        "has_null": 4,
                        "check_nn": 5,
                        "check_valid": 6,
                    }[pr]
                    val = c_tup[slot]
                if a["neg"]:
                    val = not val
                if not val:
                    return False
        return True

    def is_bad(st: tuple) -> bool:
        errs = st[2]
        return any(errs[i] for i in checked_err_indices)

    def build_witness(end_st: tuple, parent_map: dict[tuple, tuple[tuple, str] | None]) -> list[dict]:
        chain: list[tuple[tuple, str | None]] = []
        cur_s: tuple | None = end_st
        while cur_s is not None:
            pinfo = parent_map[cur_s]
            if pinfo is None:
                chain.append((cur_s, None))
                cur_s = None
            else:
                chain.append((cur_s, pinfo[1]))
                cur_s = pinfo[0]
        chain.reverse()
        err_names = ("err_rw", "err_null_constraint", "err_blocking_lock", "err_fk_integrity", "err_soft_delete")
        out: list[dict] = []
        for step_num, (st, act_lbl) in enumerate(chain):
            mpc, prel, errs, r_act, _tsd, cols_t, _fks_t = st
            row: dict = {"step": step_num}
            if act_lbl is not None:
                row["action"] = act_lbl
            row["mig_pc"] = mpc
            row["active_releases"] = [rel_order[i] for i, v in enumerate(r_act) if v]
            if has_rb:
                row["prev_release"] = prel
            row["existing_cols"] = [f"{col_u[i][0]}.{col_u[i][1]}" for i, c in enumerate(cols_t) if c[0]]
            row["null_cols"] = [f"{col_u[i][0]}.{col_u[i][1]}" for i, c in enumerate(cols_t) if c[4]]
            row["errors"] = [err_names[i] for i, v in enumerate(errs) if v]
            out.append(row)
        return out

    if not assumes_ok(s0):
        return {"status": "VACUOUS", "states_explored": 0}

    visited: dict[tuple, int] = {s0: 0}
    parent: dict[tuple, tuple[tuple, str] | None] = {s0: None}
    q: collections.deque[tuple[tuple, int]] = collections.deque([(s0, 0)])

    while q:
        st, depth = q.popleft()
        if is_bad(st):
            return {
                "status": "VIOLATION",
                "states_explored": len(visited),
                "violation_depth": depth,
                "witness": build_witness(st, parent),
            }
        if depth >= eff_horizon:
            continue

        mpc, prel, errs, r_act, t_sd, cols_t, fks_t = st
        next_candidates: list[tuple[str, tuple]] = []

        # 1. Migration step at mig_pc
        if mpc < len(steps):
            step = steps[mpc]
            op = step["op"]
            e_list = list(errs)
            ra_list = list(r_act)
            ts_list = list(t_sd)
            c_list = list(cols_t)
            fk_list = list(fks_t)
            n_prel = prel
            enabled = True

            if op == "add_column":
                ci = col_idx[(step["t"], step["c"])]
                ex, nn, df, uq, nl, cnn, cval = c_list[ci]
                if ex:
                    e_list[0] = True
                else:
                    if step["nn"] and not step["def"] and mutant != "M07-add-col-nn-no-def-allow":
                        e_list[1] = True
                    if step["uq"] and mutant != "M34-add-col-unique-lock-ignore":
                        e_list[2] = True
                    init_nl = False if mutant == "M06-add-col-no-initial-null" else (not step["def"])
                    c_list[ci] = (True, step["nn"], step["def"], step["uq"], init_nl, False, False)

            elif op == "drop_column":
                ci = col_idx[(step["t"], step["c"])]
                if not c_list[ci][0]:
                    e_list[0] = True
                if mutant != "M08-drop-col-ignore-parent-fk":
                    if any(fk_list[k][0] for k, e in enumerate(fk_u) if (e[2], e[3]) == (step["t"], step["c"])):
                        e_list[3] = True
                c_list[ci] = (False, False, False, False, False, False, False)
                for k, e in enumerate(fk_u):
                    if (e[0], e[1]) == (step["t"], step["c"]):
                        fk_list[k] = (False, False)

            elif op == "rename_column":
                ci_old = col_idx[(step["t"], step["c"])]
                ci_new = col_idx[(step["t"], step["new_c"])]
                old_tup = c_list[ci_old]
                new_tup = c_list[ci_new]
                if not old_tup[0] or new_tup[0]:
                    e_list[0] = True
                else:
                    if mutant != "M08-drop-col-ignore-parent-fk":
                        if any(fk_list[k][0] for k, e in enumerate(fk_u) if (e[2], e[3]) == (step["t"], step["c"])):
                            e_list[3] = True
                    c_list[ci_old] = (False, False, False, False, False, False, False)
                    if mutant == "M09-rename-col-drop-flags":
                        c_list[ci_new] = (True, False, False, False, False, False, False)
                    else:
                        c_list[ci_new] = (True, old_tup[1], old_tup[2], old_tup[3], old_tup[4], old_tup[5], old_tup[6])
                    if mutant == "M33-rename-col-clear-child-fk":
                        for k, e in enumerate(fk_u):
                            if (e[0], e[1]) == (step["t"], step["c"]):
                                fk_list[k] = (False, False)
                    else:
                        fk_src_for_new: dict[int, int] = {}
                        for k_old, e in enumerate(fk_u):
                            if (e[0], e[1]) == (step["t"], step["c"]):
                                k_new = fk_u.index((step["t"], step["new_c"], e[2], e[3], e[4]))
                                fk_src_for_new[k_new] = k_old
                        fk_snap = list(fk_list)
                        for k, e in enumerate(fk_u):
                            if k in fk_src_for_new:
                                fk_list[k] = fk_snap[fk_src_for_new[k]]
                            elif (e[0], e[1]) in ((step["t"], step["c"]), (step["t"], step["new_c"])):
                                fk_list[k] = (False, False)

            elif op == "backfill":
                ci = col_idx[(step["t"], step["c"])]
                ex, nn, df, uq, nl, cnn, cval = c_list[ci]
                if not ex:
                    e_list[0] = True
                elif mutant != "M10-backfill-noop":
                    c_list[ci] = (ex, nn, df, uq, False, cnn, cval)

            elif op == "set_default":
                ci = col_idx[(step["t"], step["c"])]
                ex, nn, df, uq, nl, cnn, cval = c_list[ci]
                if not ex:
                    e_list[0] = True
                elif mutant != "M11-set-default-noop":
                    c_list[ci] = (ex, nn, True, uq, nl, cnn, cval)

            elif op == "drop_default":
                ci = col_idx[(step["t"], step["c"])]
                ex, nn, df, uq, nl, cnn, cval = c_list[ci]
                if not ex:
                    e_list[0] = True
                elif mutant != "M12-drop-default-noop":
                    c_list[ci] = (ex, nn, False, uq, nl, cnn, cval)

            elif op == "add_check_not_null":
                ci = col_idx[(step["t"], step["c"])]
                ex, nn, df, uq, nl, _cnn, _cval = c_list[ci]
                if not ex:
                    e_list[0] = True
                else:
                    if step["not_valid"]:
                        c_list[ci] = (ex, nn, df, uq, nl, True, False)
                    else:
                        if nl:
                            e_list[1] = True
                        c_list[ci] = (ex, nn, df, uq, nl, True, not nl)
                        if dialect == "postgres" and mutant != "M13-pg-add-check-lock-ignore":
                            e_list[2] = True

            elif op == "validate_check":
                ci = col_idx[(step["t"], step["c"])]
                ex, nn, df, uq, nl, cnn, cval = c_list[ci]
                if not ex:
                    e_list[0] = True
                elif not cnn:
                    e_list[1] = True
                elif nl and mutant != "M14-validate-check-ignore-null":
                    e_list[1] = True
                else:
                    c_list[ci] = (ex, nn, df, uq, nl, cnn, True)

            elif op == "set_not_null":
                ci = col_idx[(step["t"], step["c"])]
                ex, nn, df, uq, nl, cnn, cval = c_list[ci]
                if not ex:
                    e_list[0] = True
                else:
                    if nl and mutant != "M15-set-nn-ignore-null":
                        e_list[1] = True
                    else:
                        c_list[ci] = (ex, True, df, uq, nl, cnn, cval)
                    if dialect == "postgres":
                        if not (cnn and cval) and mutant != "M16-pg-set-nn-lock-ignore":
                            e_list[2] = True
                    elif dialect == "mysql":
                        if not step["lock_none"] and mutant != "M17-mysql-set-nn-lock-ignore":
                            e_list[2] = True

            elif op == "drop_not_null":
                ci = col_idx[(step["t"], step["c"])]
                ex, nn, df, uq, nl, cnn, cval = c_list[ci]
                if not ex:
                    e_list[0] = True
                elif mutant != "M18-drop-nn-noop":
                    c_list[ci] = (ex, False, df, uq, nl, False, False)

            elif op == "create_index":
                ci = col_idx[(step["t"], step["c"])]
                ex, nn, df, uq, nl, cnn, cval = c_list[ci]
                if not ex:
                    e_list[0] = True
                else:
                    new_uq = True if (step["uq"] and mutant != "M21-create-index-uq-noop") else uq
                    c_list[ci] = (ex, nn, df, new_uq, nl, cnn, cval)
                    if dialect == "postgres" and not step["concurrently"] and mutant != "M19-pg-index-lock-ignore":
                        e_list[2] = True
                    elif (
                        dialect == "mysql"
                        and not step["lock_none"]
                        and mutant != "M20-mysql-index-lock-ignore"
                    ):
                        e_list[2] = True

            elif op == "add_fk":
                edge = (step["t"], step["c"], step["pt"], step["pc"], step["od"])
                k0 = fk_u.index(edge)
                ci_c = col_idx[(step["t"], step["c"])]
                ci_p = col_idx[(step["pt"], step["pc"])]
                p_uq_ok = True if mutant == "M22-add-fk-ignore-non-unique" else c_list[ci_p][3]
                if not (c_list[ci_c][0] and c_list[ci_p][0] and p_uq_ok):
                    e_list[3] = True
                fk_list[k0] = (True, not step["not_valid"])
                for k, e in enumerate(fk_u):
                    if (e[0], e[1]) == (step["t"], step["c"]) and k != k0:
                        fk_list[k] = (False, False)
                if dialect == "postgres" and not step["not_valid"] and mutant != "M23-pg-add-fk-lock-ignore":
                    e_list[2] = True
                elif dialect == "mysql" and mutant != "M24-mysql-add-fk-lock-ignore":
                    e_list[2] = True

            elif op == "validate_fk":
                c_fks = [k for k, e in enumerate(fk_u) if (e[0], e[1]) == (step["t"], step["c"])]
                if not c_fks or not any(fk_list[k][0] for k in c_fks):
                    e_list[3] = True
                for k in c_fks:
                    if fk_list[k][0]:
                        fk_list[k] = (fk_list[k][0], True)

            elif op == "drop_fk":
                for k, e in enumerate(fk_u):
                    if (e[0], e[1]) == (step["t"], step["c"]):
                        fk_list[k] = (False, False)

            elif op == "start_deploy":
                i1 = rel_order.index(step["r1"])
                i2 = rel_order.index(step["r2"])
                if not ra_list[i1]:
                    enabled = False
                else:
                    ra_list[i2] = True
                    if mutant == "M25-rolling-deploy-atomic":
                        ra_list[i1] = False
                    if has_rb:
                        n_prel = step["r1"]

            elif op == "complete_deploy":
                i1 = rel_order.index(step["r1"])
                i2 = rel_order.index(step["r2"])
                if mutant == "M25-rolling-deploy-atomic":
                    if not ra_list[i2]:
                        enabled = False
                    else:
                        ra_list[i1] = False
                else:
                    if not (ra_list[i1] and ra_list[i2]):
                        enabled = False
                    else:
                        ra_list[i1] = False

            if enabled:
                nst = (
                    mpc + 1,
                    n_prel,
                    tuple(e_list),
                    tuple(ra_list),
                    tuple(ts_list),
                    tuple(c_list),
                    tuple(fk_list),
                )
                next_candidates.append((_describe_step(mpc, step), nst))

        # 2. Concurrent application traffic actions
        for ri, r in enumerate(releases):
            if not r_act[ri]:
                continue
            rn = r["name"]

            # app_read
            e_rd = list(errs)
            if mutant != "M01-ignore-missing-read-col":
                for pair in r["reads"]:
                    if not cols_t[col_idx[pair]][0]:
                        e_rd[0] = True
                        break
            if mutant != "M30-read-ignore-soft-del-orphan":
                rset = set(r["reads"])
                rtables: list[str] = []
                for tn, _cn in r["reads"]:
                    if tn not in rtables:
                        rtables.append(tn)
                for tn in rtables:
                    for k, e in enumerate(fk_u):
                        if e[0] == tn and e[2] in sd_idx and fks_t[k][0] and t_sd[sd_idx[e[2]]]:
                            pt_sd = t_sd_col[e[2]]
                            if pt_sd is None or (e[2], pt_sd) not in rset:
                                e_rd[4] = True
            next_candidates.append(
                (f"app_read({rn})", (mpc, prel, tuple(e_rd), r_act, t_sd, cols_t, fks_t))
            )

            # app_write
            e_wr = list(errs)
            c_wr = list(cols_t)
            wset = set(r["writes"])
            wtables: list[str] = []
            for tn, _cn in r["writes"]:
                if tn not in wtables:
                    wtables.append(tn)
            if mutant != "M02-ignore-missing-write-col":
                for pair in r["writes"]:
                    if not cols_t[col_idx[pair]][0]:
                        e_wr[0] = True
                        break
            for tn in wtables:
                for ci, (ut, uc) in enumerate(col_u):
                    if ut == tn and (ut, uc) not in wset:
                        ex, nn, df, uq, nl, cnn, cval = c_wr[ci]
                        eff_df = False if mutant == "M05-write-default-ignored" else df
                        if mutant != "M03-ignore-write-unwritten-nn":
                            if ex and (nn or cnn) and not eff_df:
                                e_wr[0] = True
                        if mutant != "M04-write-no-reintroduce-null":
                            if ex and not df and not nn and not cnn:
                                c_wr[ci] = (ex, nn, df, uq, True, cnn, cval)
            next_candidates.append(
                (f"app_write({rn})", (mpc, prel, tuple(e_wr), r_act, t_sd, tuple(c_wr), fks_t))
            )

            # app_soft_delete
            for tn in r["soft_deletes"]:
                e_sd = list(errs)
                ts_sd = list(t_sd)
                sd_c = t_sd_col[tn]
                if sd_c is None:
                    e_sd[0] = True
                else:
                    ci_sd = col_idx[(tn, sd_c)]
                    if not cols_t[ci_sd][0]:
                        e_sd[0] = True
                    else:
                        ts_sd[sd_idx[tn]] = True
                        if mutant != "M29-soft-del-ignore-cascade-fk":
                            if any(fks_t[k][0] for k, e in enumerate(fk_u) if e[2] == tn and e[4] == "cascade"):
                                e_sd[4] = True
                next_candidates.append(
                    (f"app_soft_delete({rn}, {tn})", (mpc, prel, tuple(e_sd), r_act, tuple(ts_sd), cols_t, fks_t))
                )

            # app_hard_delete
            for tn in r["hard_deletes"]:
                e_hd = list(errs)
                c_hd = list(cols_t)
                for k, e in enumerate(fk_u):
                    if e[2] != tn or not fks_t[k][0]:
                        continue
                    if e[4] == "restrict":
                        if mutant != "M27-hard-del-ignore-restrict":
                            e_hd[3] = True
                    elif e[4] == "set_null":
                        ci_fk = col_idx[(e[0], e[1])]
                        ex, nn, df, uq, nl, cnn, cval = c_hd[ci_fk]
                        if nn or cnn:
                            if mutant != "M28-hard-del-ignore-set-null-nn":
                                e_hd[3] = True
                        elif ex:
                            c_hd[ci_fk] = (ex, nn, df, uq, True, cnn, cval)
                next_candidates.append(
                    (f"app_hard_delete({rn}, {tn})", (mpc, prel, tuple(e_hd), r_act, t_sd, tuple(c_hd), fks_t))
                )

        # 3. Rollback action
        if has_rb and mutant != "M26-rollback-disabled" and mpc > 0 and prel != "none":
            rb_act = tuple(rn == prel for rn in rel_order)
            next_candidates.append(
                ("rollback_release", (mpc, "none", errs, rb_act, t_sd, cols_t, fks_t))
            )

        nd = depth + 1
        for act_lbl, nst in next_candidates:
            if not assumes_ok(nst):
                continue
            if nst not in visited:
                visited[nst] = nd
                parent[nst] = (st, act_lbl)
                q.append((nst, nd))

    return {"status": "VERIFIED", "states_explored": len(visited)}


# ---------------------------------------------------------------------------
# Symbolic 1-step Side B semantics for per-instance DRAT translation validation
# ---------------------------------------------------------------------------


def _csuf(t: str, c: str) -> str:
    return f"{len(t)}_{t}__{c}"


def _sx_keep(vname: str, _vals: list) -> list:
    return ["==", ["cur", vname], ["next", vname]]


def _sx_iff_bool(vname: str, expr) -> list:
    return [
        "or",
        ["and", ["next", vname, True], expr],
        ["and", ["next", vname, False], ["not", expr]],
    ]


def _sx_ite_const(cond_var: str, cur_var: str, new_const: bool) -> list:
    if new_const:
        return ["or", ["cur", cur_var, True], ["not", ["cur", cond_var, True]]]
    return ["and", ["cur", cond_var, True], ["cur", cur_var, True]]


def _sx_or(items: list):
    if not items:
        return False
    if len(items) == 1:
        return items[0]
    return ["or", *items]


def _sx_assume_atom(a: dict, fk_u: list[tuple[str, str, str, str, str]]):
    pr = a["pred"]
    if pr == "active":
        base: object = ["cur", "rel_active_" + a["r"], True]
    elif pr == "soft_deleted":
        base = ["cur", "tbl_sd_" + a["t"], True]
    elif pr in ("fk_active", "fk_valid"):
        pref = "fk_act_" if pr == "fk_active" else "fk_val_"
        ks = [k for k, e in enumerate(fk_u) if (e[0], e[1]) == (a["t"], a["c"])]
        base = _sx_or([["cur", f"{pref}{k}", True] for k in ks])
    else:
        s = _csuf(a["t"], a["c"])
        vmap = {
            "col_exists": "col_ex_" + s,
            "has_null": "col_null_" + s,
            "not_null": "col_nn_" + s,
            "has_default": "col_def_" + s,
            "is_unique": "col_uq_" + s,
            "check_nn": "col_chknn_" + s,
            "check_valid": "col_chkval_" + s,
        }
        base = ["cur", vmap[pr], True]
    return ["not", base] if a["neg"] else base


def semantics(text: str) -> dict:
    """Build plain-JSON 1-step symbolic semantics for per-instance DRAT translation validation."""
    prog = _parse_program(text)
    dialect: str = prog["dialect"]
    releases: list[dict] = prog["releases"]
    rel_order: list[str] = prog["rel_order"]
    steps: list[dict] = prog["steps"]
    col_u: list[tuple[str, str]] = prog["col_universe"]
    fk_u: list[tuple[str, str, str, str, str]] = prog["fk_universe"]
    sd_tables: list[str] = prog["sd_tables"]
    t_sd_col: dict[str, str | None] = prog["t_sd_col"]
    num_mig = len(steps)
    has_rb = prog["allow_rollback"] and len(releases) >= 1

    vars_meta: list[dict] = []
    all_vars: list[tuple[str, list]] = []

    mig_vals = list(range(num_mig + 1))
    vars_meta.append({"name": "mig_pc", "kind": "int", "values": mig_vals, "label": "mig_pc"})
    all_vars.append(("mig_pc", mig_vals))

    if has_rb:
        rb_vals = ["rel_none", *("rel_" + rn for rn in rel_order)]
        rb_lbls = ["none", *rel_order]
        vars_meta.append(
            {
                "name": "prev_rel",
                "kind": "enum",
                "values": rb_vals,
                "label": "prev_release",
                "value_labels": rb_lbls,
            }
        )
        all_vars.append(("prev_rel", rb_vals))

    def add_bool_var(vname: str, lbl: str) -> None:
        vars_meta.append({"name": vname, "kind": "bool", "label": lbl})
        all_vars.append((vname, [True, False]))

    for pol in ALL_POLICIES:
        ev = POLICY_ERR_VAR[pol]
        add_bool_var(ev, ev)
    for rn in rel_order:
        add_bool_var("rel_active_" + rn, f"active({rn})")
    for tn in sd_tables:
        add_bool_var("tbl_sd_" + tn, f"soft_deleted({tn})")
    for tn, cn in col_u:
        s = _csuf(tn, cn)
        add_bool_var("col_ex_" + s, f"exists({tn}.{cn})")
        add_bool_var("col_nn_" + s, f"not_null({tn}.{cn})")
        add_bool_var("col_def_" + s, f"default({tn}.{cn})")
        add_bool_var("col_uq_" + s, f"unique({tn}.{cn})")
        add_bool_var("col_null_" + s, f"has_null({tn}.{cn})")
        add_bool_var("col_chknn_" + s, f"check_nn({tn}.{cn})")
        add_bool_var("col_chkval_" + s, f"check_valid({tn}.{cn})")
    for k, e in enumerate(fk_u):
        add_bool_var(f"fk_act_{k}", f"fk_active({e[0]}.{e[1]}->{e[2]}.{e[3]}[{e[4]}])")
        add_bool_var(f"fk_val_{k}", f"fk_valid({e[0]}.{e[1]}->{e[2]}.{e[3]}[{e[4]}])")

    # Init
    init_parts: list = ["and", ["cur", "mig_pc", 0]]
    if has_rb:
        init_parts.append(["cur", "prev_rel", "rel_none"])
    for pol in ALL_POLICIES:
        init_parts.append(["cur", POLICY_ERR_VAR[pol], False])
    for rn in rel_order:
        init_parts.append(["cur", "rel_active_" + rn, rn == prog["initial_release"]])
    for tn in sd_tables:
        init_parts.append(["cur", "tbl_sd_" + tn, False])
    for tn, cn in col_u:
        s = _csuf(tn, cn)
        ic = prog["init_cols"].get((tn, cn))
        if ic is None:
            init_parts.append(["cur", "col_ex_" + s, False])
            init_parts.append(["cur", "col_nn_" + s, False])
            init_parts.append(["cur", "col_def_" + s, False])
            init_parts.append(["cur", "col_uq_" + s, False])
            init_parts.append(["cur", "col_null_" + s, False])
        else:
            init_parts.append(["cur", "col_ex_" + s, True])
            init_parts.append(["cur", "col_nn_" + s, bool(ic["nn"])])
            init_parts.append(["cur", "col_def_" + s, bool(ic["def"])])
            init_parts.append(["cur", "col_uq_" + s, bool(ic["uq"])])
            init_parts.append(["cur", "col_null_" + s, (not ic["nn"]) and (not ic["def"])])
        init_parts.append(["cur", "col_chknn_" + s, False])
        init_parts.append(["cur", "col_chkval_" + s, False])
    for k in range(len(fk_u)):
        in_init = k in prog["init_fk_set"]
        init_parts.append(["cur", f"fk_act_{k}", in_init])
        init_parts.append(["cur", f"fk_val_{k}", in_init])

    # Assume
    assume_expr: list = [
        "and",
        *[["and", *[_sx_assume_atom(a, fk_u) for a in conj]] for conj in prog["assumes"]],
    ]

    def finish_rel(guards: list, updates: dict[str, object]) -> list:
        rel: list = ["and", *guards]
        for vname, dom_vals in all_vars:
            if vname in updates:
                rel.append(updates[vname])
            else:
                rel.append(_sx_keep(vname, dom_vals))
        return rel

    transitions: list[dict] = []

    # 1. Migration actions
    for idx, step in enumerate(steps):
        guards: list = [["cur", "mig_pc", idx]]
        upd: dict[str, object] = {"mig_pc": ["next", "mig_pc", idx + 1]}
        op = step["op"]

        if op == "add_column":
            s = _csuf(step["t"], step["c"])
            ex_var = "col_ex_" + s
            upd["err_rw"] = _sx_iff_bool("err_rw", ["or", ["cur", "err_rw", True], ["cur", ex_var, True]])
            if step["nn"] and not step["def"]:
                upd["err_null_constraint"] = _sx_iff_bool(
                    "err_null_constraint",
                    ["or", ["cur", "err_null_constraint", True], ["not", ["cur", ex_var, True]]],
                )
            if step["uq"]:
                upd["err_blocking_lock"] = _sx_iff_bool(
                    "err_blocking_lock",
                    ["or", ["cur", "err_blocking_lock", True], ["not", ["cur", ex_var, True]]],
                )
            upd[ex_var] = ["next", ex_var, True]
            upd["col_nn_" + s] = _sx_iff_bool("col_nn_" + s, _sx_ite_const(ex_var, "col_nn_" + s, step["nn"]))
            upd["col_def_" + s] = _sx_iff_bool("col_def_" + s, _sx_ite_const(ex_var, "col_def_" + s, step["def"]))
            upd["col_uq_" + s] = _sx_iff_bool("col_uq_" + s, _sx_ite_const(ex_var, "col_uq_" + s, step["uq"]))
            upd["col_null_" + s] = _sx_iff_bool("col_null_" + s, _sx_ite_const(ex_var, "col_null_" + s, not step["def"]))
            upd["col_chknn_" + s] = _sx_iff_bool("col_chknn_" + s, _sx_ite_const(ex_var, "col_chknn_" + s, False))
            upd["col_chkval_" + s] = _sx_iff_bool("col_chkval_" + s, _sx_ite_const(ex_var, "col_chkval_" + s, False))

        elif op == "drop_column":
            s = _csuf(step["t"], step["c"])
            upd["err_rw"] = _sx_iff_bool(
                "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s, True]]]
            )
            pfks = [k for k, e in enumerate(fk_u) if (e[2], e[3]) == (step["t"], step["c"])]
            if pfks:
                upd["err_fk_integrity"] = _sx_iff_bool(
                    "err_fk_integrity",
                    ["or", ["cur", "err_fk_integrity", True], *[["cur", f"fk_act_{k}", True] for k in pfks]],
                )
            for pref in ("col_ex_", "col_nn_", "col_def_", "col_uq_", "col_null_", "col_chknn_", "col_chkval_"):
                upd[pref + s] = ["next", pref + s, False]
            for k, e in enumerate(fk_u):
                if (e[0], e[1]) == (step["t"], step["c"]):
                    upd[f"fk_act_{k}"] = ["next", f"fk_act_{k}", False]
                    upd[f"fk_val_{k}"] = ["next", f"fk_val_{k}", False]

        elif op == "rename_column":
            s_old = _csuf(step["t"], step["c"])
            s_new = _csuf(step["t"], step["new_c"])
            ok_expr = ["and", ["cur", "col_ex_" + s_old, True], ["not", ["cur", "col_ex_" + s_new, True]]]
            upd["err_rw"] = _sx_iff_bool(
                "err_rw",
                [
                    "or",
                    ["cur", "err_rw", True],
                    ["not", ["cur", "col_ex_" + s_old, True]],
                    ["cur", "col_ex_" + s_new, True],
                ],
            )
            pfks = [k for k, e in enumerate(fk_u) if (e[2], e[3]) == (step["t"], step["c"])]
            if pfks:
                upd["err_fk_integrity"] = _sx_iff_bool(
                    "err_fk_integrity",
                    [
                        "or",
                        ["cur", "err_fk_integrity", True],
                        ["and", ok_expr, _sx_or([["cur", f"fk_act_{k}", True] for k in pfks])],
                    ],
                )
            upd["col_ex_" + s_old] = _sx_iff_bool(
                "col_ex_" + s_old, ["and", ["not", ok_expr], ["cur", "col_ex_" + s_old, True]]
            )
            upd["col_ex_" + s_new] = _sx_iff_bool(
                "col_ex_" + s_new, ["or", ok_expr, ["cur", "col_ex_" + s_new, True]]
            )
            for pref in ("col_nn_", "col_def_", "col_uq_", "col_null_", "col_chknn_", "col_chkval_"):
                upd[pref + s_old] = _sx_iff_bool(
                    pref + s_old, ["and", ["not", ok_expr], ["cur", pref + s_old, True]]
                )
                upd[pref + s_new] = _sx_iff_bool(
                    pref + s_new,
                    [
                        "or",
                        ["and", ok_expr, ["cur", pref + s_old, True]],
                        ["and", ["not", ok_expr], ["cur", pref + s_new, True]],
                    ],
                )
            fk_src_for_new_sx: dict[int, int] = {}
            for k_old, e in enumerate(fk_u):
                if (e[0], e[1]) == (step["t"], step["c"]):
                    k_new = fk_u.index((step["t"], step["new_c"], e[2], e[3], e[4]))
                    fk_src_for_new_sx[k_new] = k_old
            for k, e in enumerate(fk_u):
                if k in fk_src_for_new_sx:
                    k_old = fk_src_for_new_sx[k]
                    upd[f"fk_act_{k}"] = _sx_iff_bool(
                        f"fk_act_{k}",
                        [
                            "or",
                            ["and", ok_expr, ["cur", f"fk_act_{k_old}", True]],
                            ["and", ["not", ok_expr], ["cur", f"fk_act_{k}", True]],
                        ],
                    )
                    upd[f"fk_val_{k}"] = _sx_iff_bool(
                        f"fk_val_{k}",
                        [
                            "or",
                            ["and", ok_expr, ["cur", f"fk_val_{k_old}", True]],
                            ["and", ["not", ok_expr], ["cur", f"fk_val_{k}", True]],
                        ],
                    )
                elif (e[0], e[1]) in ((step["t"], step["c"]), (step["t"], step["new_c"])):
                    upd[f"fk_act_{k}"] = _sx_iff_bool(
                        f"fk_act_{k}", ["and", ["not", ok_expr], ["cur", f"fk_act_{k}", True]]
                    )
                    upd[f"fk_val_{k}"] = _sx_iff_bool(
                        f"fk_val_{k}", ["and", ["not", ok_expr], ["cur", f"fk_val_{k}", True]]
                    )

        elif op == "backfill":
            s = _csuf(step["t"], step["c"])
            upd["err_rw"] = _sx_iff_bool(
                "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s, True]]]
            )
            upd["col_null_" + s] = _sx_iff_bool(
                "col_null_" + s, ["and", ["not", ["cur", "col_ex_" + s, True]], ["cur", "col_null_" + s, True]]
            )

        elif op == "set_default":
            s = _csuf(step["t"], step["c"])
            upd["err_rw"] = _sx_iff_bool(
                "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s, True]]]
            )
            upd["col_def_" + s] = _sx_iff_bool(
                "col_def_" + s, ["or", ["cur", "col_def_" + s, True], ["cur", "col_ex_" + s, True]]
            )

        elif op == "drop_default":
            s = _csuf(step["t"], step["c"])
            upd["err_rw"] = _sx_iff_bool(
                "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s, True]]]
            )
            upd["col_def_" + s] = _sx_iff_bool(
                "col_def_" + s, ["and", ["not", ["cur", "col_ex_" + s, True]], ["cur", "col_def_" + s, True]]
            )

        elif op == "add_check_not_null":
            s = _csuf(step["t"], step["c"])
            upd["err_rw"] = _sx_iff_bool(
                "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s, True]]]
            )
            upd["col_chknn_" + s] = _sx_iff_bool(
                "col_chknn_" + s, ["or", ["cur", "col_chknn_" + s, True], ["cur", "col_ex_" + s, True]]
            )
            if step["not_valid"]:
                upd["col_chkval_" + s] = _sx_iff_bool(
                    "col_chkval_" + s, ["and", ["not", ["cur", "col_ex_" + s, True]], ["cur", "col_chkval_" + s, True]]
                )
            else:
                upd["err_null_constraint"] = _sx_iff_bool(
                    "err_null_constraint",
                    [
                        "or",
                        ["cur", "err_null_constraint", True],
                        ["and", ["cur", "col_ex_" + s, True], ["cur", "col_null_" + s, True]],
                    ],
                )
                upd["col_chkval_" + s] = _sx_iff_bool(
                    "col_chkval_" + s,
                    [
                        "or",
                        ["and", ["cur", "col_ex_" + s, True], ["not", ["cur", "col_null_" + s, True]]],
                        ["and", ["not", ["cur", "col_ex_" + s, True]], ["cur", "col_chkval_" + s, True]],
                    ],
                )
                if dialect == "postgres":
                    upd["err_blocking_lock"] = _sx_iff_bool(
                        "err_blocking_lock",
                        ["or", ["cur", "err_blocking_lock", True], ["cur", "col_ex_" + s, True]],
                    )

        elif op == "validate_check":
            s = _csuf(step["t"], step["c"])
            upd["err_rw"] = _sx_iff_bool(
                "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s, True]]]
            )
            upd["err_null_constraint"] = _sx_iff_bool(
                "err_null_constraint",
                [
                    "or",
                    ["cur", "err_null_constraint", True],
                    [
                        "and",
                        ["cur", "col_ex_" + s, True],
                        ["or", ["not", ["cur", "col_chknn_" + s, True]], ["cur", "col_null_" + s, True]],
                    ],
                ],
            )
            upd["col_chkval_" + s] = _sx_iff_bool(
                "col_chkval_" + s,
                [
                    "or",
                    ["cur", "col_chkval_" + s, True],
                    [
                        "and",
                        ["cur", "col_ex_" + s, True],
                        ["cur", "col_chknn_" + s, True],
                        ["not", ["cur", "col_null_" + s, True]],
                    ],
                ],
            )

        elif op == "set_not_null":
            s = _csuf(step["t"], step["c"])
            upd["err_rw"] = _sx_iff_bool(
                "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s, True]]]
            )
            upd["err_null_constraint"] = _sx_iff_bool(
                "err_null_constraint",
                [
                    "or",
                    ["cur", "err_null_constraint", True],
                    ["and", ["cur", "col_ex_" + s, True], ["cur", "col_null_" + s, True]],
                ],
            )
            upd["col_nn_" + s] = _sx_iff_bool(
                "col_nn_" + s,
                [
                    "or",
                    ["cur", "col_nn_" + s, True],
                    ["and", ["cur", "col_ex_" + s, True], ["not", ["cur", "col_null_" + s, True]]],
                ],
            )
            if dialect == "postgres":
                upd["err_blocking_lock"] = _sx_iff_bool(
                    "err_blocking_lock",
                    [
                        "or",
                        ["cur", "err_blocking_lock", True],
                        [
                            "and",
                            ["cur", "col_ex_" + s, True],
                            ["not", ["and", ["cur", "col_chknn_" + s, True], ["cur", "col_chkval_" + s, True]]],
                        ],
                    ],
                )
            elif dialect == "mysql" and not step["lock_none"]:
                upd["err_blocking_lock"] = _sx_iff_bool(
                    "err_blocking_lock",
                    ["or", ["cur", "err_blocking_lock", True], ["cur", "col_ex_" + s, True]],
                )

        elif op == "drop_not_null":
            s = _csuf(step["t"], step["c"])
            upd["err_rw"] = _sx_iff_bool(
                "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s, True]]]
            )
            for pref in ("col_nn_", "col_chknn_", "col_chkval_"):
                upd[pref + s] = _sx_iff_bool(
                    pref + s, ["and", ["not", ["cur", "col_ex_" + s, True]], ["cur", pref + s, True]]
                )

        elif op == "create_index":
            s = _csuf(step["t"], step["c"])
            upd["err_rw"] = _sx_iff_bool(
                "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s, True]]]
            )
            if step["uq"]:
                upd["col_uq_" + s] = _sx_iff_bool(
                    "col_uq_" + s, ["or", ["cur", "col_uq_" + s, True], ["cur", "col_ex_" + s, True]]
                )
            if (dialect == "postgres" and not step["concurrently"]) or (
                dialect == "mysql" and not step["lock_none"]
            ):
                upd["err_blocking_lock"] = _sx_iff_bool(
                    "err_blocking_lock",
                    ["or", ["cur", "err_blocking_lock", True], ["cur", "col_ex_" + s, True]],
                )

        elif op == "add_fk":
            edge = (step["t"], step["c"], step["pt"], step["pc"], step["od"])
            k0 = fk_u.index(edge)
            sc = _csuf(step["t"], step["c"])
            sp = _csuf(step["pt"], step["pc"])
            fk_ok = ["and", ["cur", "col_ex_" + sc, True], ["cur", "col_ex_" + sp, True], ["cur", "col_uq_" + sp, True]]
            upd["err_fk_integrity"] = _sx_iff_bool(
                "err_fk_integrity", ["or", ["cur", "err_fk_integrity", True], ["not", fk_ok]]
            )
            upd[f"fk_act_{k0}"] = ["next", f"fk_act_{k0}", True]
            upd[f"fk_val_{k0}"] = ["next", f"fk_val_{k0}", not step["not_valid"]]
            for k, e in enumerate(fk_u):
                if (e[0], e[1]) == (step["t"], step["c"]) and k != k0:
                    upd[f"fk_act_{k}"] = ["next", f"fk_act_{k}", False]
                    upd[f"fk_val_{k}"] = ["next", f"fk_val_{k}", False]
            if (dialect == "postgres" and not step["not_valid"]) or dialect == "mysql":
                upd["err_blocking_lock"] = ["next", "err_blocking_lock", True]

        elif op == "validate_fk":
            cfks = [k for k, e in enumerate(fk_u) if (e[0], e[1]) == (step["t"], step["c"])]
            if not cfks:
                upd["err_fk_integrity"] = ["next", "err_fk_integrity", True]
            else:
                upd["err_fk_integrity"] = _sx_iff_bool(
                    "err_fk_integrity",
                    [
                        "or",
                        ["cur", "err_fk_integrity", True],
                        ["and", *[["not", ["cur", f"fk_act_{k}", True]] for k in cfks]],
                    ],
                )
                for k in cfks:
                    upd[f"fk_val_{k}"] = _sx_iff_bool(
                        f"fk_val_{k}", ["or", ["cur", f"fk_val_{k}", True], ["cur", f"fk_act_{k}", True]]
                    )

        elif op == "drop_fk":
            for k, e in enumerate(fk_u):
                if (e[0], e[1]) == (step["t"], step["c"]):
                    upd[f"fk_act_{k}"] = ["next", f"fk_act_{k}", False]
                    upd[f"fk_val_{k}"] = ["next", f"fk_val_{k}", False]

        elif op == "start_deploy":
            guards.append(["cur", "rel_active_" + step["r1"], True])
            upd["rel_active_" + step["r2"]] = ["next", "rel_active_" + step["r2"], True]
            if has_rb:
                upd["prev_rel"] = ["next", "prev_rel", "rel_" + step["r1"]]

        elif op == "complete_deploy":
            guards.append(["cur", "rel_active_" + step["r1"], True])
            guards.append(["cur", "rel_active_" + step["r2"], True])
            upd["rel_active_" + step["r1"]] = ["next", "rel_active_" + step["r1"], False]

        transitions.append(
            {
                "name": f"act_mig_{idx}",
                "label": _describe_step(idx, step),
                "rel": finish_rel(guards, upd),
            }
        )

    # 2. Concurrent application traffic actions
    sd_set = set(sd_tables)
    for r in releases:
        rn = r["name"]
        rg = [["cur", "rel_active_" + rn, True]]

        # app_read
        upd_rd: dict[str, object] = {}
        miss_r = [["not", ["cur", "col_ex_" + _csuf(tn, cn), True]] for tn, cn in r["reads"]]
        if miss_r:
            upd_rd["err_rw"] = _sx_iff_bool("err_rw", ["or", ["cur", "err_rw", True], *miss_r])
        rset = set(r["reads"])
        rtables: list[str] = []
        for tn, _cn in r["reads"]:
            if tn not in rtables:
                rtables.append(tn)
        sd_orph: list = []
        for tn in rtables:
            for k, e in enumerate(fk_u):
                if e[0] == tn and e[2] in sd_set:
                    pt_sd = t_sd_col[e[2]]
                    if pt_sd is None or (e[2], pt_sd) not in rset:
                        sd_orph.append(["and", ["cur", f"fk_act_{k}", True], ["cur", "tbl_sd_" + e[2], True]])
        if sd_orph:
            upd_rd["err_soft_delete"] = _sx_iff_bool(
                "err_soft_delete", ["or", ["cur", "err_soft_delete", True], *sd_orph]
            )
        transitions.append(
            {"name": "act_read_" + rn, "label": f"app_read({rn})", "rel": finish_rel(rg, upd_rd)}
        )

        # app_write
        upd_wr: dict[str, object] = {}
        wset = set(r["writes"])
        wtables: list[str] = []
        for tn, _cn in r["writes"]:
            if tn not in wtables:
                wtables.append(tn)
        wr_bad: list = [["not", ["cur", "col_ex_" + _csuf(tn, cn), True]] for tn, cn in r["writes"]]
        for tn in wtables:
            for ut, uc in col_u:
                if ut == tn and (ut, uc) not in wset:
                    s = _csuf(ut, uc)
                    wr_bad.append(
                        [
                            "and",
                            ["cur", "col_ex_" + s, True],
                            ["or", ["cur", "col_nn_" + s, True], ["cur", "col_chknn_" + s, True]],
                            ["not", ["cur", "col_def_" + s, True]],
                        ]
                    )
                    reintro = [
                        "and",
                        ["cur", "col_ex_" + s, True],
                        ["not", ["cur", "col_def_" + s, True]],
                        ["not", ["cur", "col_nn_" + s, True]],
                        ["not", ["cur", "col_chknn_" + s, True]],
                    ]
                    upd_wr["col_null_" + s] = _sx_iff_bool(
                        "col_null_" + s, ["or", ["cur", "col_null_" + s, True], reintro]
                    )
        if wr_bad:
            upd_wr["err_rw"] = _sx_iff_bool("err_rw", ["or", ["cur", "err_rw", True], *wr_bad])
        transitions.append(
            {"name": "act_write_" + rn, "label": f"app_write({rn})", "rel": finish_rel(rg, upd_wr)}
        )

        # app_soft_delete
        for tn in r["soft_deletes"]:
            upd_sd: dict[str, object] = {}
            sd_c = t_sd_col[tn]
            if sd_c is None:
                upd_sd["err_rw"] = ["next", "err_rw", True]
            else:
                s_sd = _csuf(tn, sd_c)
                upd_sd["err_rw"] = _sx_iff_bool(
                    "err_rw", ["or", ["cur", "err_rw", True], ["not", ["cur", "col_ex_" + s_sd, True]]]
                )
                upd_sd["tbl_sd_" + tn] = _sx_iff_bool(
                    "tbl_sd_" + tn, ["or", ["cur", "tbl_sd_" + tn, True], ["cur", "col_ex_" + s_sd, True]]
                )
                cfks = [k for k, e in enumerate(fk_u) if e[2] == tn and e[4] == "cascade"]
                if cfks:
                    upd_sd["err_soft_delete"] = _sx_iff_bool(
                        "err_soft_delete",
                        [
                            "or",
                            ["cur", "err_soft_delete", True],
                            [
                                "and",
                                ["cur", "col_ex_" + s_sd, True],
                                _sx_or([["cur", f"fk_act_{k}", True] for k in cfks]),
                            ],
                        ],
                    )
            transitions.append(
                {
                    "name": f"act_sdel_{len(rn)}_{rn}__{tn}",
                    "label": f"app_soft_delete({rn}, {tn})",
                    "rel": finish_rel(rg, upd_sd),
                }
            )

        # app_hard_delete
        for tn in r["hard_deletes"]:
            upd_hd: dict[str, object] = {}
            hd_bad: list = []
            sn_by_col: dict[tuple[str, str], list[int]] = {}
            for k, e in enumerate(fk_u):
                if e[2] != tn:
                    continue
                if e[4] == "restrict":
                    hd_bad.append(["cur", f"fk_act_{k}", True])
                elif e[4] == "set_null":
                    sfk = _csuf(e[0], e[1])
                    hd_bad.append(
                        [
                            "and",
                            ["cur", f"fk_act_{k}", True],
                            ["or", ["cur", "col_nn_" + sfk, True], ["cur", "col_chknn_" + sfk, True]],
                        ]
                    )
                    sn_by_col.setdefault((e[0], e[1]), []).append(k)
            if hd_bad:
                upd_hd["err_fk_integrity"] = _sx_iff_bool(
                    "err_fk_integrity", ["or", ["cur", "err_fk_integrity", True], *hd_bad]
                )
            for (ct, fkc), ks in sn_by_col.items():
                sfk = _csuf(ct, fkc)
                upd_hd["col_null_" + sfk] = _sx_iff_bool(
                    "col_null_" + sfk,
                    [
                        "or",
                        ["cur", "col_null_" + sfk, True],
                        [
                            "and",
                            _sx_or([["cur", f"fk_act_{k}", True] for k in ks]),
                            ["cur", "col_ex_" + sfk, True],
                            ["not", ["cur", "col_nn_" + sfk, True]],
                            ["not", ["cur", "col_chknn_" + sfk, True]],
                        ],
                    ],
                )
            transitions.append(
                {
                    "name": f"act_hdel_{len(rn)}_{rn}__{tn}",
                    "label": f"app_hard_delete({rn}, {tn})",
                    "rel": finish_rel(rg, upd_hd),
                }
            )

    # 3. Rollback action
    if has_rb:
        rb_guards = [
            ["or", *[["cur", "mig_pc", v] for v in range(1, num_mig + 1)]],
            ["not", ["cur", "prev_rel", "rel_none"]],
        ]
        upd_rb: dict[str, object] = {"prev_rel": ["next", "prev_rel", "rel_none"]}
        for rn in rel_order:
            upd_rb["rel_active_" + rn] = _sx_iff_bool("rel_active_" + rn, ["cur", "prev_rel", "rel_" + rn])
        transitions.append(
            {"name": "act_rollback", "label": "rollback_release", "rel": finish_rel(rb_guards, upd_rb)}
        )

    bad_expr = ["or", *[["cur", POLICY_ERR_VAR[p], True] for p in prog["checks"]]]

    return {
        "mode": "bmc",
        "horizon": prog["horizon"],
        "vars": vars_meta,
        "init": init_parts,
        "assume": assume_expr,
        "transitions": transitions,
        "bad": bad_expr,
    }
