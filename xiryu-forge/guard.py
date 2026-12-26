"""`xiryu guard`: data-driven extract -> default policy -> check in one command (Issue #25).

A *pack* (a built-in name or a `.toml` file, schema `xiryu-guard-pack/v1`) selects one of the two
bundled extractors (`config_policy`: Compose / Kubernetes / OpenAPI 3.x / Terraform plan JSON, via
`config_extract`; `sql_migration`: PostgreSQL / MySQL migrations, via `sql_extract`) and lists the
policy checks to run on what it extracts. Each check becomes one bounded spec that is verified by the
same pipeline as `check --domain config_policy` / `check --domain sql_migration`.

SECURITY INVARIANT: a pack is data. Nothing in it can name a program, a shell command, a Python
module, a domain directory or a policy file: the extractor is one of two literal names, every other
string is validated against a closed grammar, and unknown keys anywhere are rejected (fail closed).
The only path-like pack value is `releases`, a bare file name of a TOML/JSON data manifest next to
the migrations. External extractors are supported only through `--from-stdin`, so whoever runs them is
the caller, never the pack. This module starts no process itself; the verification pipeline it calls
runs only the solver / kernels / bundled extractor binary it already uses for `check`.

Verdicts are never upgraded: a unit passes only if every applicable check is VERIFIED, or VIOLATION
explicitly waived by a valid (unexpired) waiver with a target, a check and a reason. ERROR,
SPEC ERROR, DOMAIN MISMATCH, INCONCLUSIVE, VACUOUS and REJECTED cannot be waived. An expired waiver
fails the run. Exit code: the maximum over all results (VERIFIED / WAIVED 0, VIOLATION / expired
waiver 1, errors 2, INCONCLUSIVE / VACUOUS 3, REJECTED 4), as for `check` with several specs.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import stat
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import agent_output
import py_text
import runner
from runner import XiryuError

PACK_SCHEMA = "xiryu-guard-pack/v1"
WAIVERS_SCHEMA = "xiryu-guard-waivers/v1"
AUDIT_SCHEMA = "xiryu-guard-audit/v1"
REPORT_SCHEMA = "xiryu-guard/v1"  # `--json` / `--json-out` (Issue #36)
SARIF_SCHEMA_URI = "https://json.schemastore.org/sarif-2.1.0.json"
SARIF_VERSION = "2.1.0"
TOOL_NAME = "xiryu-guard"
TOOL_URI = "https://github.com/CAPHTECH/xiryu"

BUILTIN_PACK_DIR = Path(__file__).resolve().parent / "guard_packs"
EXTRACTORS = ("config_policy", "sql_migration")
CONFIG_FORMATS = ("auto", "aws_iam", "compose", "k8s", "k8s_rbac", "openapi", "terraform")
SQL_DIALECTS = ("postgres", "mysql")
UNITS = ("file", "directory")
# The properties of the shipped `config_policy` template (tests check this list against it).
CONFIG_PROPERTIES = (
    "forbid_flag",
    "forbid_public_db",
    "forbid_broad_public_db",
    "forbid_external_db",
    "require_auth",
    "require_encryption",
    "require_healthy",
    "no_single_point_of_failure",
)
SQL_POLICIES = (
    "read_write_safety",
    "backfill_safety",
    "zero_downtime_lock",
    "fk_integrity",
    "soft_delete_integrity",
)

MAX_PACK_BYTES = 256 * 1024
MAX_WAIVER_BYTES = 1024 * 1024
MAX_CHECKS = 64
MAX_TEXT = 300
MAX_EXPR = 400

_PACK_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_CHECK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# A config_policy expression: one line of identifiers, numbers, operators, `count(m in p: m.f)`.
# No `#` (comment), quotes, backslash, semicolon or newline, so it cannot end the property line.
_EXPR_RE = re.compile(r"[A-Za-z0-9_ ()<>=!+\-*,.:{}]+")
_EACH_RE = re.compile(r"[A-Za-z0-9_*?]+")
_GLOB_RE = re.compile(r"[^\x00-\x1f\x7f]+")
_RELEASES_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\.(?:toml|json)")
_DECL_RE = re.compile(r"^(?:var|int)\s+([A-Za-z_][A-Za-z0-9_]*)\b", re.M)

# Kubernetes kinds the extractor may be told to ignore (config_extract.SAFE_IGNORABLE_K8S_KINDS).
_NOT_APPLICABLE_MARKERS = ("cannot detect config format",)
# Extractor refusals that mean "nothing in this unit is modeled", not "cannot read it": no check applies.
_NOTHING_MODELED_MARKERS = (
    "contains no modeled resources after ignoring kinds",  # only passive kinds the pack ignores
    "Terraform plan contains no managed resources",  # e.g. a plan with only data sources / outputs
)

PACK_KEYS = {"schema", "pack", "target", "check"}
PACK_TABLE_KEYS = {
    "name",
    "description",
    "extractor",
    "unit",
    "format",
    "ignore_kinds",
    "max_replicas",
    "skip_unmodeled_kinds",
    "dialect",
    "releases",
    "allow_rollback",
    "horizon",
}
CONFIG_ONLY_KEYS = {"format", "ignore_kinds", "max_replicas", "skip_unmodeled_kinds"}
SQL_ONLY_KEYS = {"dialect", "releases", "allow_rollback", "horizon"}
TARGET_KEYS = {"include", "exclude"}
CHECK_KEYS = {"id", "property", "expr", "each", "requires_any", "message", "hint", "locate"}
WAIVER_FILE_KEYS = {"schema", "waiver"}
WAIVER_KEYS = {"target", "check", "reason", "expires", "pack"}


class GuardError(XiryuError):
    """Invalid pack / waiver file / arguments: fail closed (exit 2) before anything is checked."""


# --------------------------------------------------------------------------------- data model
@dataclass(frozen=True)
class Check:
    id: str
    property: str
    message: str
    hint: str
    expr: str | None = None
    each: str | None = None
    requires_any: str | None = None
    locate: str | None = None


@dataclass(frozen=True)
class Pack:
    name: str
    source: str  # "builtin:<name>" or the pack file path as given
    extractor: str
    unit: str
    checks: tuple[Check, ...]
    include: tuple[str, ...]
    exclude: tuple[str, ...] = ()
    description: str = ""
    format: str = "auto"
    ignore_kinds: tuple[str, ...] = ()
    max_replicas: int = 4
    skip_unmodeled_kinds: bool = False
    dialect: str | None = None
    releases: str | None = None
    allow_rollback: bool = False
    horizon: int | None = None


@dataclass
class Waiver:
    index: int
    target: str
    check: str
    reason: str
    expires: _dt.date | None
    pack: str | None
    expired: bool
    used: int = 0
    _rx: "Glob | None" = None

    def matches(self, pack: str, unit: str, check_id: str) -> bool:
        if self.pack is not None and self.pack != pack:
            return False
        if self.check != "*" and self.check != check_id:
            return False
        assert self._rx is not None
        return bool(self._rx.match(unit))


@dataclass
class Unit:
    name: str  # display / waiver / SARIF path (posix, relative to the working directory)
    files: list[Path]  # files read for this unit (in order)
    labels: list[str]  # display path of each file
    stdin_text: str | None = None
    # Files of the unit the extractor did not read (format not detected / not the pack's format): not applicable.
    not_applicable: list[str] = field(default_factory=list)


@dataclass
class Finding:
    unit: str
    check: str  # check id, or "extract" for unit-level errors
    entity: str | None
    status: str  # VERIFIED VIOLATION WAIVED NOT_APPLICABLE SPEC ERROR ERROR DOMAIN MISMATCH INCONCLUSIVE VACUOUS REJECTED WAIVER EXPIRED
    message: str
    hint: str = ""
    location: tuple[str, int] | None = None  # (uri path, line)
    waiver: Waiver | None = None
    expired_waiver: Waiver | None = None

    @property
    def code(self) -> int:
        if self.status in ("VERIFIED", "WAIVED", "NOT_APPLICABLE"):
            return 0
        if self.status in ("VIOLATION", "WAIVER EXPIRED"):
            return 1
        if self.status in runner.CHECK_EXIT_CODES:
            return runner.CHECK_EXIT_CODES[self.status]
        return 2


# --------------------------------------------------------------------------------- validation
def _printable(x: str) -> str:
    return py_text.printable(x)


def _err(where: str, msg: str) -> GuardError:
    return GuardError(f"{where}: {msg}")


def _keys(where: str, obj: Any, allowed: set[str]) -> dict:
    if not isinstance(obj, dict):
        raise _err(where, f"expected a table, got {type(obj).__name__}")
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise _err(where, f"unknown key(s) {', '.join(map(repr, unknown))} (allowed: {', '.join(sorted(allowed))})")
    return obj


def _text(where: str, val: Any, *, limit: int = MAX_TEXT, rx: re.Pattern | None = None, empty: bool = False) -> str:
    if not isinstance(val, str):
        raise _err(where, f"expected a string, got {type(val).__name__}")
    if not val.strip() and not empty:
        raise _err(where, "must not be empty")
    if len(val) > limit:
        raise _err(where, f"longer than {limit} characters")
    if not val.isprintable():
        raise _err(where, "contains control, newline or other non-printable characters")
    if rx is not None and not rx.fullmatch(val):
        raise _err(where, f"invalid value {val!r}")
    return val


def _str_list(where: str, val: Any, *, rx: re.Pattern | None = None, limit: int = 64) -> tuple[str, ...]:
    if not isinstance(val, list):
        raise _err(where, f"expected an array of strings, got {type(val).__name__}")
    if len(val) > limit:
        raise _err(where, f"more than {limit} entries")
    return tuple(_text(f"{where}[{i}]", v, rx=rx) for i, v in enumerate(val))


def _choice(where: str, val: Any, choices: tuple[str, ...]) -> str:
    if not isinstance(val, str) or val not in choices:
        raise _err(where, f"must be one of {', '.join(choices)}, got {val!r}")
    return val


def _bool(where: str, val: Any) -> bool:
    if not isinstance(val, bool):
        raise _err(where, f"expected true or false, got {val!r}")
    return val


def _int(where: str, val: Any, lo: int, hi: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or not lo <= val <= hi:
        raise _err(where, f"expected an integer in {lo}..{hi}, got {val!r}")
    return val


def _load_toml(path: Path, label: str, limit: int) -> dict:
    try:
        if not path.is_file():
            raise GuardError(f"{label} not found or not a regular file: {path}")
        if path.stat().st_size > limit:
            raise GuardError(f"{label} {path} is larger than {limit} bytes")
        raw = path.read_bytes()
    except OSError as e:
        raise GuardError(f"cannot read {label} {path}: {e.strerror or e}") from e
    if len(raw) > limit:
        raise GuardError(f"{label} {path} is larger than {limit} bytes")
    try:
        return tomllib.loads(raw.decode("utf-8").removeprefix("\ufeff"))
    except UnicodeDecodeError as e:
        raise GuardError(f"{label} {path} is not UTF-8: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise GuardError(f"{label} {path} is not valid TOML: {e}") from e


def parse_pack(doc: dict, source: str) -> Pack:
    """Validate a parsed pack document (fail closed on anything unexpected)."""
    where = f"pack {source}"
    _keys(where, doc, PACK_KEYS)
    if doc.get("schema") != PACK_SCHEMA:
        raise _err(where, f"schema must be {PACK_SCHEMA!r}, got {doc.get('schema')!r}")
    if "pack" not in doc:
        raise _err(where, "missing [pack] table")
    p = _keys(f"{where} [pack]", doc["pack"], PACK_TABLE_KEYS)
    for req in ("name", "extractor"):
        if req not in p:
            raise _err(f"{where} [pack]", f"missing required key {req!r}")
    name = _text(f"{where} [pack].name", p["name"], rx=_PACK_NAME_RE)
    extractor = _choice(f"{where} [pack].extractor", p["extractor"], EXTRACTORS)
    wrong = sorted(set(p) & (SQL_ONLY_KEYS if extractor == "config_policy" else CONFIG_ONLY_KEYS))
    if wrong:
        raise _err(f"{where} [pack]", f"key(s) {', '.join(map(repr, wrong))} do not apply to extractor {extractor!r}")
    kw: dict[str, Any] = {}
    if "description" in p:
        kw["description"] = _text(f"{where} [pack].description", p["description"], empty=True)
    default_unit = "file" if extractor == "config_policy" else "directory"
    unit = _choice(f"{where} [pack].unit", p.get("unit", default_unit), UNITS)
    if extractor == "config_policy":
        kw["format"] = _choice(f"{where} [pack].format", p.get("format", "auto"), CONFIG_FORMATS)
        if "ignore_kinds" in p:
            import config_extract

            kinds = _str_list(f"{where} [pack].ignore_kinds", p["ignore_kinds"])
            bad = sorted(set(kinds) - set(config_extract.SAFE_IGNORABLE_K8S_KINDS))
            if bad:
                raise _err(
                    f"{where} [pack].ignore_kinds",
                    f"{', '.join(map(repr, bad))} cannot be ignored (only the passive kinds "
                    f"{', '.join(sorted(config_extract.SAFE_IGNORABLE_K8S_KINDS))})",
                )
            if kw["format"] not in ("auto", "k8s"):
                raise _err(f"{where} [pack].ignore_kinds", "only applies to format 'k8s' or 'auto'")
            kw["ignore_kinds"] = kinds
        if "max_replicas" in p:
            kw["max_replicas"] = _int(f"{where} [pack].max_replicas", p["max_replicas"], 1, 64)
        if "skip_unmodeled_kinds" in p:
            kw["skip_unmodeled_kinds"] = _bool(f"{where} [pack].skip_unmodeled_kinds", p["skip_unmodeled_kinds"])
            if kw["format"] not in ("auto", "k8s", "k8s_rbac"):
                raise _err(f"{where} [pack].skip_unmodeled_kinds", "only applies to format 'k8s', 'k8s_rbac' or 'auto'")
    else:
        if "dialect" in p:
            kw["dialect"] = _choice(f"{where} [pack].dialect", p["dialect"], SQL_DIALECTS)
        if "releases" in p:
            kw["releases"] = _text(f"{where} [pack].releases", p["releases"], rx=_RELEASES_RE)
        if "allow_rollback" in p:
            kw["allow_rollback"] = _bool(f"{where} [pack].allow_rollback", p["allow_rollback"])
        if "horizon" in p:
            kw["horizon"] = _int(f"{where} [pack].horizon", p["horizon"], 0, 32)
    if "target" not in doc:
        raise _err(where, "missing [target] table")
    t = _keys(f"{where} [target]", doc["target"], TARGET_KEYS)
    if "include" not in t:
        raise _err(f"{where} [target]", "missing required key 'include'")
    include = _str_list(f"{where} [target].include", t["include"], rx=_GLOB_RE)
    if not include:
        raise _err(f"{where} [target].include", "must not be empty")
    exclude = _str_list(f"{where} [target].exclude", t.get("exclude", []), rx=_GLOB_RE)
    for g in include + exclude:
        glob_regex(g)  # validates
    raw_checks = doc.get("check")
    if not isinstance(raw_checks, list) or not raw_checks:
        raise _err(where, "needs at least one [[check]]")
    if len(raw_checks) > MAX_CHECKS:
        raise _err(where, f"more than {MAX_CHECKS} checks")
    checks: list[Check] = []
    seen: set[str] = set()
    for i, rc in enumerate(raw_checks):
        cw = f"{where} [[check]] #{i + 1}"
        c = _keys(cw, rc, CHECK_KEYS)
        for req in ("id", "property", "message", "hint"):
            if req not in c:
                raise _err(cw, f"missing required key {req!r}")
        cid = _text(f"{cw}.id", c["id"], rx=_CHECK_ID_RE)
        if cid in seen:
            raise _err(cw, f"duplicate check id {cid!r}")
        seen.add(cid)
        ck: dict[str, Any] = {
            "id": cid,
            "message": _text(f"{cw}.message", c["message"]),
            "hint": _text(f"{cw}.hint", c["hint"]),
        }
        if "locate" in c:
            ck["locate"] = _text(f"{cw}.locate", c["locate"], limit=120)
        if extractor == "sql_migration":
            ck["property"] = _choice(f"{cw}.property", c["property"], SQL_POLICIES)
            extra = sorted(set(c) & {"expr", "each", "requires_any"})
            if extra:
                raise _err(cw, f"key(s) {', '.join(map(repr, extra))} do not apply to extractor 'sql_migration'")
        else:
            ck["property"] = _choice(f"{cw}.property", c["property"], CONFIG_PROPERTIES)
            if "expr" not in c:
                raise _err(cw, "missing required key 'expr'")
            expr = _text(f"{cw}.expr", c["expr"], limit=MAX_EXPR, rx=_EXPR_RE)
            braces = re.sub(r"\{var\}", "", expr)
            if "{" in braces or "}" in braces:
                raise _err(f"{cw}.expr", "braces are only allowed as the `{var}` placeholder")
            if re.search(r"\bwhen\b", expr):
                # `<property> <expr> when <cond>` would make the check vacuous whenever <cond> is false.
                raise _err(f"{cw}.expr", "a `when` clause is not allowed: a guard check must hold unconditionally")
            if "each" in c:
                each = _text(f"{cw}.each", c["each"], limit=64, rx=_EACH_RE)
                if "*" not in each and "?" not in each:
                    raise _err(f"{cw}.each", "must contain a `*` or `?` wildcard")
                if "{var}" not in expr:
                    raise _err(f"{cw}.expr", "an `each` check must use the `{var}` placeholder")
                ck["each"] = each
            elif "{var}" in expr:
                raise _err(f"{cw}.expr", "`{var}` needs `each`")
            if "requires_any" in c:
                ck["requires_any"] = _text(f"{cw}.requires_any", c["requires_any"], limit=64, rx=_EACH_RE)
            ck["expr"] = expr
        checks.append(Check(**ck))
    return Pack(
        name=name,
        source=source,
        extractor=extractor,
        unit=unit,
        checks=tuple(checks),
        include=include,
        exclude=exclude,
        **kw,
    )


def builtin_pack_names() -> list[str]:
    return sorted(p.stem for p in BUILTIN_PACK_DIR.glob("*.toml"))


def load_pack(arg: str) -> Pack:
    """`arg` is a path (contains a path separator or ends with `.toml`) or a built-in pack name.

    A bare name is never looked up in the working directory, so a file named like a built-in
    pack cannot shadow it.
    """
    if arg.endswith(".toml") or "/" in arg or "\\" in arg or os.sep in arg:
        return parse_pack(_load_toml(Path(arg), "pack file", MAX_PACK_BYTES), arg)
    if _PACK_NAME_RE.fullmatch(arg) and arg in builtin_pack_names():
        return parse_pack(_load_toml(BUILTIN_PACK_DIR / f"{arg}.toml", "built-in pack", MAX_PACK_BYTES), f"builtin:{arg}")
    raise GuardError(
        f"unknown pack {arg!r}: use a built-in pack ({', '.join(builtin_pack_names())}) "
        "or a path to a .toml pack file"
    )


# --------------------------------------------------------------------------------- waivers
def utc_today() -> _dt.date:
    return _dt.datetime.now(_dt.timezone.utc).date()


def load_waivers(path: Path, today: _dt.date) -> list[Waiver]:
    doc = _load_toml(path, "waivers file", MAX_WAIVER_BYTES)
    where = f"waivers {path}"
    _keys(where, doc, WAIVER_FILE_KEYS)
    if doc.get("schema") != WAIVERS_SCHEMA:
        raise _err(where, f"schema must be {WAIVERS_SCHEMA!r}, got {doc.get('schema')!r}")
    raw = doc.get("waiver", [])
    if not isinstance(raw, list):
        raise _err(where, "`waiver` must be an array of tables ([[waiver]])")
    out: list[Waiver] = []
    for i, rw in enumerate(raw):
        ww = f"{where} [[waiver]] #{i + 1}"
        w = _keys(ww, rw, WAIVER_KEYS)
        for req in ("target", "check", "reason"):
            if req not in w:
                raise _err(ww, f"missing required key {req!r} (a waiver needs a target, a check and a reason)")
        target = _text(f"{ww}.target", w["target"], rx=_GLOB_RE)
        rx = glob_regex(target)
        check = _text(f"{ww}.check", w["check"], limit=64)
        if check != "*" and not _CHECK_ID_RE.fullmatch(check):
            raise _err(f"{ww}.check", f"must be a check id or '*', got {check!r}")
        reason = _text(f"{ww}.reason", w["reason"])
        if len(reason.strip()) < 3:
            raise _err(f"{ww}.reason", "must explain why the finding is accepted")
        expires: _dt.date | None = None
        if "expires" in w:
            ev = w["expires"]
            if isinstance(ev, _dt.datetime) or not isinstance(ev, (_dt.date, str)):
                raise _err(f"{ww}.expires", f"expected a date (YYYY-MM-DD), got {ev!r}")
            if isinstance(ev, str):
                try:
                    ev = _dt.date.fromisoformat(ev) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", ev) else None
                except ValueError:
                    ev = None
                if ev is None:
                    raise _err(f"{ww}.expires", f"expected a date (YYYY-MM-DD), got {w['expires']!r}")
            expires = ev
        pack = _text(f"{ww}.pack", w["pack"], rx=_PACK_NAME_RE) if "pack" in w else None
        out.append(
            Waiver(
                index=i + 1,
                target=target,
                check=check,
                reason=reason,
                expires=expires,
                pack=pack,
                expired=expires is not None and today > expires,
                _rx=rx,
            )
        )
    return out


# --------------------------------------------------------------------------------- discovery
def _wild_match(pat: str, s: str) -> bool:
    """`*` = any run, `?` = one character; greedy with one backtrack point, O(len(pat) * len(s)).

    Not a regular expression: pack and waiver patterns are untrusted, and a backtracking regex built from
    repeated wildcards takes exponential-like time.
    """
    pi = si = 0
    star, mark = -1, 0
    while si < len(s):
        if pi < len(pat) and (pat[pi] == "?" or pat[pi] == s[si]):
            pi += 1
            si += 1
        elif pi < len(pat) and pat[pi] == "*":
            star, mark = pi, si
            pi += 1
        elif star >= 0:
            pi = star + 1
            mark += 1
            si = mark
        else:
            return False
    while pi < len(pat) and pat[pi] == "*":
        pi += 1
    return pi == len(pat)


class Glob:
    """A path glob: a `**` segment = any number of directories; `*` / `?` stay within one segment."""

    def __init__(self, pat: str) -> None:
        if not pat or pat.startswith("/"):
            raise GuardError(f"glob {pat!r} must be a non-empty relative pattern")
        segs = pat.split("/")
        for seg in segs:
            if "**" in seg and seg != "**":
                raise GuardError(f"glob {pat!r}: `**` must be a whole path segment (`**/x`, `a/**`)")
        # consecutive `**` segments mean the same as one
        self.segs = [g for i, g in enumerate(segs) if not (g == "**" and i > 0 and segs[i - 1] == "**")]
        self.pattern = pat

    def match(self, path: str) -> bool:
        parts = path.split("/")
        segs = self.segs
        memo: dict[tuple[int, int], bool] = {}

        def go(i: int, j: int) -> bool:
            key = (i, j)
            if key in memo:
                return memo[key]
            if i == len(segs):
                r = j == len(parts)
            elif segs[i] == "**":
                r = any(go(i + 1, k) for k in range(j, len(parts) + 1))
            else:
                r = j < len(parts) and _wild_match(segs[i], parts[j]) and go(i + 1, j + 1)
            memo[key] = r
            return r

        return go(0, 0)


def glob_regex(pat: str) -> Glob:
    """Compile (and validate) a path glob; kept under its old name for the call sites."""
    return Glob(pat)


def _rel(p: Path, cwd: Path) -> str:
    """Path relative to the working directory; absolute (posix form) if it lies outside it."""
    try:
        r = os.path.relpath(p, cwd)
    except ValueError:  # another drive on Windows
        r = str(p)
    if r == ".." or r.startswith(".." + os.sep) or r.startswith("../"):
        r = os.path.abspath(p)
    return Path(r).as_posix()


def _norm_listed(path: str) -> str:
    s = path.strip()
    # Only the platform's own separators become `/`: on POSIX a backslash is an ordinary file-name
    # character (`app\\prod/compose.yml` is a legal name), and rewriting it would never match the file.
    for sep in (os.sep, os.altsep):
        if sep and sep != "/":
            s = s.replace(sep, "/")
    while s.startswith("./"):
        s = s[2:]
    return Path(s).as_posix() if s else s


@dataclass
class Discovery:
    files: list[tuple[str, Path]] = field(default_factory=list)  # (rel posix, path)
    explicit: set[str] = field(default_factory=set)
    excluded: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (rel, reason)
    unreadable: set[str] = field(default_factory=set)  # rel of directories/files that could not be listed/stat'ed


_SKIP_DIRS = {".git", ".hg", ".svn"}


def discover(targets: list[str], include: tuple[str, ...], exclude: tuple[str, ...], cwd: Path, *, helm_skip: bool) -> Discovery:
    inc = [glob_regex(g) for g in include]
    exc = [glob_regex(g) for g in exclude]
    d = Discovery()
    seen: set[str] = set()

    def add(rel: str, p: Path, explicit: bool) -> None:
        if rel in seen:
            return
        seen.add(rel)
        d.files.append((rel, p))
        if explicit:
            d.explicit.add(rel)

    def unreadable(e: OSError) -> None:
        # Fail closed: a directory (or entry) that cannot be read may hold selected files, so it is reported
        # as not checked (ERROR) unless it is excluded explicitly; it never silently drops out of the run.
        where = Path(e.filename) if e.filename else None
        rel = _rel(where, cwd) if where is not None else "?"
        if any(r.match(rel) for r in exc):
            return
        if rel not in d.unreadable:
            d.unreadable.add(rel)
            d.skipped.append((rel, f"cannot read it ({e.strerror or e})"))

    for t in targets:
        tp = Path(t)
        if tp.is_symlink():
            d.skipped.append((_rel(tp, cwd), "symbolic link (not followed)"))
            continue
        if tp.is_file():
            add(_rel(tp, cwd), tp, True)
            continue
        if not tp.is_dir():
            raise GuardError(f"target not found: {t}")
        for root, dirs, files in os.walk(tp, onerror=unreadable, followlinks=False):
            rp = Path(root)
            keep = []
            for dn in sorted(dirs):
                full = rp / dn
                if dn in _SKIP_DIRS:
                    continue
                if full.is_symlink():
                    d.skipped.append((_rel(full, cwd), "symbolic link (not followed)"))
                    continue
                keep.append(dn)
            dirs[:] = keep
            if helm_skip and (rp / "Chart.yaml").is_file():
                # A Helm chart: its templates are not manifests until rendered.
                for sub_root, sub_dirs, sub_files in os.walk(rp, onerror=unreadable, followlinks=False):
                    sub_dirs[:] = sorted(x for x in sub_dirs if x not in _SKIP_DIRS)
                    for fn in sorted(sub_files):
                        rel = _rel(Path(sub_root) / fn, cwd)
                        if any(r.match(rel) for r in inc) and not any(r.match(rel) for r in exc):
                            d.skipped.append((rel, "Helm chart (render it, e.g. `helm template`, and pipe it to --from-stdin)"))
                dirs[:] = []
                continue
            for fn in sorted(files):
                full = rp / fn
                rel = _rel(full, cwd)
                if not any(r.match(rel) for r in inc):
                    continue
                if any(r.match(rel) for r in exc):
                    d.excluded += 1
                    continue
                try:
                    st = full.lstat()
                except OSError as e:
                    unreadable(e)
                    continue
                if stat.S_ISLNK(st.st_mode):
                    d.skipped.append((rel, "symbolic link (not followed)"))
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                add(rel, full, False)
    return d


def group_units(pack: Pack, files: list[tuple[str, Path]]) -> list[Unit]:
    if pack.unit == "file":
        return [Unit(rel, [p], [rel]) for rel, p in files]
    groups: dict[str, Unit] = {}
    for rel, p in files:
        parent = Path(rel).parent.as_posix()
        u = groups.setdefault(parent, Unit(parent, [], []))
        u.files.append(p)
        u.labels.append(rel)
    for u in groups.values():
        order = sorted(range(len(u.files)), key=lambda i: u.labels[i])
        u.files = [u.files[i] for i in order]
        u.labels = [u.labels[i] for i in order]
    return [groups[k] for k in sorted(groups)]


# --------------------------------------------------------------------------------- evaluation
def declared_vars(facts: str) -> list[str]:
    return _DECL_RE.findall(facts)


class _FactPattern:
    """`each` / `requires_any` over fact names (identifiers): `*` / `?` wildcards, no regex."""

    def __init__(self, pat: str) -> None:
        self.pat = pat

    def match(self, name: str) -> bool:
        return _wild_match(self.pat, name)


def _wild_regex(pat: str) -> _FactPattern:
    return _FactPattern(pat)


def _hint_for_error(msg: str, pack: Pack) -> str:
    m = msg.lower()
    if "yaml parse error" in m or "json" in m and "parse" in m:
        return "fix the syntax, or exclude the file (--exclude) if it is a template; render templates first and pipe them with --from-stdin"
    if "unsupported kubernetes kind" in m:
        return ("the extractor does not model this kind: render/split the manifests, exclude the file, or (passive "
                "metadata/RBAC/storage kinds only) list it in `ignore_kinds` of a custom pack")
    if "collides with" in m:
        return "the unit mixes objects whose names collide: split the manifests into one directory per application, or use a custom pack with unit = \"file\""
    if "undeclared table" in m:
        return "declare the table in the releases manifest (`tables`) next to the migrations, or include the migration that creates it"
    if "limit" in m and ("sql_migration" in m or "exceed" in m):
        return ("the sql_migration model is bounded: limit the unit to the migrations of this change with --include "
                "(e.g. --include 'db/migrations/0042_*.sql') or move them into a directory of their own, and declare the "
                "tables they touch in the releases manifest")
    if "after_unknown" in m:
        return ("a value is only known after apply, so the plan cannot be decided: make it known in the plan "
                "(literal or resolved reference) or check the applied state's plan; errors cannot be waived")
    if "not found on path" in m or "kernel binary" in m:
        return "install the solver/kernels (see README Install) or set XIRYU_CADICAL / XIRYU_KERNEL"
    if pack.extractor == "sql_migration":
        return "guard fails closed on SQL it cannot model; see docs/guard.en.md (SQL migrations) for the supported statements"
    return "guard fails closed on input it cannot model; see docs/guard.en.md for what each extractor reads"


def _first_line(msg: str) -> str:
    return _printable(" ".join(str(msg).split()))


def _locate(unit: Unit, needle: str | None) -> tuple[str, int]:
    if unit.stdin_text is not None:
        if needle:
            for n, line in enumerate(unit.stdin_text.splitlines(), 1):
                if needle in line:
                    return unit.name, n
        return unit.name, 1
    if needle:
        for p, label in zip(unit.files, unit.labels):
            try:
                with p.open(encoding="utf-8", errors="replace") as fh:
                    for n, line in enumerate(fh, 1):
                        if needle in line:
                            return label, n
            except OSError:
                continue
    return unit.labels[0], 1


def _read_text(p: Path) -> str:
    try:
        raw = p.read_bytes()
    except OSError as e:
        raise XiryuError(f"cannot read {p}: {e.strerror or e}") from e
    try:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            # UTF-16 with a byte order mark, e.g. `terraform show -json plan > plan.json` in Windows PowerShell.
            return raw.decode("utf-16").removeprefix("\ufeff")
        return raw.decode("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError as e:
        raise XiryuError(f"{p} is not UTF-8 text: {e}") from e


def _classify_error(e: BaseException) -> str:
    import bmc_compiler
    import domain_engine

    if isinstance(e, bmc_compiler.XrySpecError):
        return "SPEC ERROR"
    if isinstance(e, domain_engine.DomainMismatchError):
        return "DOMAIN MISMATCH"
    return "ERROR"


_GENERATED_SPEC_RE = re.compile(r"\S*xiryu-guard-[^\s/\\]+[/\\]u\d+[/\\]\d+\.(?:dsl|sqlm)")


_GENERATED_BASENAME_RE = re.compile(r"(?<![\w/\\.-])\d{4}\.(?:dsl|sqlm)(?=:)")


def _scrub(msg: str) -> str:
    """Name the generated per-check spec instead of its temporary path (gone after the run)."""
    return _GENERATED_BASENAME_RE.sub("<generated spec>", _GENERATED_SPEC_RE.sub("<generated spec>", msg))


def _results_to_findings(unit: Unit, items: list, instances: list[tuple[Check, str | None]]) -> list[Finding]:
    out: list[Finding] = []
    if len(items) != len(instances):
        raise GuardError(f"internal: {len(items)} result(s) for {len(instances)} check(s) of {unit.name}")
    for (chk, entity), (_sp, res, err) in zip(instances, items):
        loc = _locate(unit, chk.locate)
        if err is not None:
            status = _classify_error(err)
            out.append(Finding(unit.name, chk.id, entity, status, _scrub(_first_line(err)),
                               "the extracted spec was refused by the checker: check that the pack (dialect, format) matches the input, or report it", loc))
        elif res is None:
            out.append(Finding(unit.name, chk.id, entity, "ERROR", "no result", "", loc))
        else:
            status = res.status
            msg = chk.message if status == "VIOLATION" else f"{status}: {_scrub(_first_line(res.detail or ''))}"
            out.append(Finding(unit.name, chk.id, entity, status, msg, chk.hint if status == "VIOLATION" else "", loc))
    return out


def _config_unit(pack: Pack, unit: Unit, checks: tuple[Check, ...], work: Path, opts: dict) -> list[Finding]:
    import config_extract
    import declarative_domain
    from declarative_schema import TEMPLATES_DIR

    texts: list[str] = []
    detected = None
    sources = [(unit.name, unit.stdin_text)] if unit.stdin_text is not None else list(zip(unit.labels, unit.files))
    applicable: list[str] = []
    for label, src in sources:
        try:
            text = src if isinstance(src, str) else _read_text(src)
            fname = Path(label).name if unit.stdin_text is None or opts.get("stdin_name") else ""
            fmt = config_extract.detect_format(text, filename=fname)
        except XiryuError as e:
            msg = _first_line(e)
            if any(mk in msg for mk in _NOT_APPLICABLE_MARKERS) and unit.stdin_text is None:
                unit.not_applicable.append(label)
                continue
            shown = msg if label == unit.name else f"{label}: {msg}"
            return [Finding(unit.name, "extract", None, "ERROR", shown, _hint_for_error(msg, pack), (label, 1))]
        if pack.format != "auto" and fmt != pack.format:
            if unit.stdin_text is not None:
                return [Finding(unit.name, "extract", None, "ERROR",
                                f"stdin is {fmt}, but pack {pack.name!r} reads {pack.format}", "pipe the input the pack expects", (label, 1))]
            unit.not_applicable.append(label)
            continue
        if detected is not None and fmt != detected:
            return [Finding(unit.name, "extract", None, "ERROR",
                            f"{label}: mixes {detected} and {fmt} in one unit", "use a pack with an explicit `format` or `unit = \"file\"`", (label, 1))]
        detected = fmt
        texts.append(text)
        applicable.append(label)
    if not texts:
        return [Finding(unit.name, "*", None, "NOT_APPLICABLE", f"no {pack.format if pack.format != 'auto' else 'supported config'} documents", "")]
    if len(texts) > 1:
        if detected != "k8s":
            return [Finding(unit.name, "extract", None, "ERROR",
                            f"{len(texts)} {detected} files in one unit; only Kubernetes manifests can be combined",
                            "use `unit = \"file\"` for this format", (applicable[0], 1))]
        joined = "\n---\n".join(t if t.endswith("\n") else t + "\n" for t in texts)
    else:
        joined = texts[0]
    unit.labels, unit.files = (applicable, [p for lab, p in zip(unit.labels, unit.files) if lab in applicable]) if unit.stdin_text is None else (unit.labels, unit.files)
    try:
        facts = config_extract.extract_config(
            joined,
            fmt=detected,
            filename=Path(applicable[0]).name if unit.stdin_text is None else (opts.get("stdin_name") or ""),
            max_replicas=pack.max_replicas,
            ignore_kinds=pack.ignore_kinds if detected == "k8s" else (),
        )
    except XiryuError as e:
        msg = _first_line(e)
        if any(mk in msg for mk in _NOTHING_MODELED_MARKERS):
            return [Finding(unit.name, "*", None, "NOT_APPLICABLE", msg, "")]
        loc = _locate(unit, None)
        if len(texts) == 1 and unit.stdin_text is None and applicable[0] != unit.name:
            msg, loc = f"{applicable[0]}: {msg}", (applicable[0], 1)
        elif len(texts) > 1:
            # Name the file that fails on its own, so the next action is clear.
            for label, text in zip(applicable, texts):
                try:
                    config_extract.extract_config(text, fmt=detected, filename=Path(label).name, max_replicas=pack.max_replicas,
                                                  ignore_kinds=pack.ignore_kinds if detected == "k8s" else ())
                except XiryuError as e1:
                    if _first_line(e1) == msg:
                        msg, loc = f"{label}: {msg}", (label, 1)
                        break
        return [Finding(unit.name, "extract", None, "ERROR", msg, _hint_for_error(msg, pack), loc)]
    names = declared_vars(facts)
    instances: list[tuple[Check, str | None, str]] = []
    out: list[Finding] = []
    for chk in checks:
        assert chk.expr is not None
        if chk.requires_any and not any(_wild_regex(chk.requires_any).match(n) for n in names):
            out.append(Finding(unit.name, chk.id, None, "NOT_APPLICABLE", f"no fact matches {chk.requires_any}", ""))
            continue
        if chk.each:
            rx = _wild_regex(chk.each)
            matched = [n for n in names if rx.match(n)]
            if not matched:
                out.append(Finding(unit.name, chk.id, None, "NOT_APPLICABLE", f"no fact matches {chk.each}", ""))
            for n in matched:
                instances.append((chk, n, chk.expr.replace("{var}", n)))
        else:
            instances.append((chk, None, chk.expr))
    if not instances:
        return out
    paths: list[Path] = []
    for i, (chk, _ent, expr) in enumerate(instances):
        sp = work / f"{i:04d}.dsl"
        sp.write_text(f"# xiryu guard: pack {pack.name}, check {chk.id}\nmode bmc\nsteps 0\n{facts}\n{chk.property} {expr}\n", encoding="utf-8")
        paths.append(sp)
    items = declarative_domain.verify_declarative_specs(TEMPLATES_DIR / "config_policy.toml", paths)
    out.extend(_results_to_findings(unit, items, [(c, e) for c, e, _x in instances]))
    return out


def _sql_prepare(pack: Pack, unit: Unit, checks: tuple[Check, ...], work: Path, opts: dict) -> list[Finding] | list[Path]:
    """Extract one `.sqlm` per check for `unit` into `work`; findings instead if the unit cannot be extracted."""
    import sql_extract

    if unit.stdin_text is not None:
        src = work / "stdin.sql"
        src.write_text(unit.stdin_text, encoding="utf-8")
        inputs: list[Path] = [src]
        releases = opts.get("releases")
    else:
        inputs = list(unit.files)
        releases = None
        if pack.releases:
            cand = unit.files[0].parent / pack.releases
            if cand.is_symlink():
                return [Finding(unit.name, "extract", None, "ERROR", f"{pack.releases} is a symbolic link (not followed)",
                                "replace it with a regular file", _locate(unit, None))]
            if cand.is_file():
                releases = cand

    def extract(policies: list[str]) -> str:
        return sql_extract.extract_sql_migration(
            inputs,
            dialect=pack.dialect,
            releases_path=releases,
            allow_rollback=pack.allow_rollback,
            horizon=pack.horizon,
            checks=policies,
        )

    try:
        extract([c.property for c in checks])
        paths: list[Path] = []
        for i, chk in enumerate(checks):
            sp = work / f"{i:04d}.sqlm"
            sp.write_text(extract([chk.property]), encoding="utf-8")
            paths.append(sp)
    except XiryuError as e:
        msg = _first_line(e).replace(str(work) + os.sep, "").replace(str(work), "")
        return [Finding(unit.name, "extract", None, "ERROR", msg, _hint_for_error(msg, pack), _locate(unit, None))]
    return paths


def evaluate_units(pack: Pack, units: list[Unit], checks: tuple[Check, ...], opts: dict) -> list[Finding]:
    """All findings, unit by unit. sql_migration units share one acceptance-gate run."""
    out: list[Finding] = []
    with runner._private_dir(prefix="xiryu-guard-") as root:
        pending: list[tuple[Unit, list[Path]]] = []
        for n, unit in enumerate(units):
            work = root / f"u{n:05d}"
            work.mkdir()
            try:
                if pack.extractor == "config_policy":
                    out.extend(_config_unit(pack, unit, checks, work, opts))
                    continue
                prep = _sql_prepare(pack, unit, checks, work, opts)
            except XiryuError as e:
                msg = _first_line(e)
                out.append(Finding(unit.name, "extract", None, _classify_error(e), msg, _hint_for_error(msg, pack), _locate(unit, None)))
                continue
            if prep and isinstance(prep[0], Finding):
                out.extend(prep)  # type: ignore[arg-type]
            else:
                pending.append((unit, prep))  # type: ignore[arg-type]
        if pending:
            import domain_engine

            all_paths = [p for _u, ps in pending for p in ps]
            try:
                items = domain_engine.verify_domain_specs("sql_migration", all_paths)
            except XiryuError as e:
                msg = _first_line(e)
                for unit, _ps in pending:
                    out.extend(Finding(unit.name, c.id, None, _classify_error(e), msg, _hint_for_error(msg, pack), _locate(unit, None)) for c in checks)
                return out
            k = 0
            for unit, ps in pending:
                out.extend(_results_to_findings(unit, items[k:k + len(ps)], [(c, None) for c in checks]))
                k += len(ps)
    return out


def apply_waivers(pack: Pack, findings: list[Finding], waivers: list[Waiver]) -> None:
    for f in findings:
        if f.status != "VIOLATION":
            continue
        for w in waivers:
            if not w.matches(pack.name, f.unit, f.check):
                continue
            if w.expired:
                f.expired_waiver = f.expired_waiver or w
                continue
            w.used += 1
            f.status, f.waiver = "WAIVED", w
            break


# --------------------------------------------------------------------------------- reports
RESULT_LABELS = {0: "PASS", 1: "FAIL", 2: "ERROR", 3: "INCONCLUSIVE", 4: "REJECTED"}


def sarif_document(pack: Pack | None, findings: list[Finding], *, version: str, exit_code: int, notifications: list[str], waivers_path: str | None) -> dict:
    rules: list[dict] = []
    index: dict[str, int] = {}

    def rule(rid: str, short: str, help_text: str, props: dict | None = None) -> str:
        if rid not in index:
            index[rid] = len(rules)
            r: dict[str, Any] = {
                "id": rid,
                "name": rid,
                "shortDescription": {"text": short},
                "help": {"text": help_text or short},
                "defaultConfiguration": {"level": "error"},
            }
            if props:
                r["properties"] = props
            rules.append(r)
        return rid

    if pack is not None:
        for c in pack.checks:
            rule(c.id, c.message, c.hint, {"xiryuProperty": c.property, "xiryuPack": pack.name})
    results: list[dict] = []
    for f in findings:
        if f.status in ("VERIFIED", "NOT_APPLICABLE"):
            continue
        if f.status == "WAIVER EXPIRED":
            rid = rule("xiryu-guard/waiver-expired", "A waiver has expired", "renew the waiver with a new reason and date, or fix the finding")
        elif f.check in index and f.status in ("VIOLATION", "WAIVED"):
            rid = f.check
        else:
            rid = rule("xiryu-guard/no-verdict", "No verdict: the input could not be extracted or checked", "fix the input or the pack; guard fails closed")
        uri, line = f.location or (f.unit, 1)
        text = f"{f.message}" + (f" [{f.entity}]" if f.entity else "") + (f" (unit {f.unit})" if f.unit != uri else "")
        if f.status not in ("VIOLATION", "WAIVED"):
            text = f"{f.status}: {text}"
        if f.hint:
            text += f". Next: {f.hint}"
        res: dict[str, Any] = {
            "ruleId": rid,
            "ruleIndex": index[rid],
            "level": "error",
            "message": {"text": text},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": (
                            {"uri": Path(uri).as_uri()} if Path(uri).is_absolute()
                            else {"uri": quote(uri, safe="/-._~"), "uriBaseId": "%SRCROOT%"}
                        ),
                        "region": {"startLine": max(1, int(line))},
                    }
                }
            ],
            "partialFingerprints": {
                "xiryuGuard/v1": hashlib.sha256(f"{rid}|{f.check}|{f.unit}|{f.entity or ''}".encode()).hexdigest()
            },
            "properties": {"xiryuStatus": f.status, "xiryuUnit": f.unit},
        }
        if f.status == "WAIVED" and f.waiver is not None:
            w = f.waiver
            res["suppressions"] = [
                {
                    "kind": "external",
                    "status": "accepted",
                    "justification": w.reason + (f" (expires {w.expires.isoformat()})" if w.expires else ""),
                }
            ]
        results.append(res)
    run: dict[str, Any] = {
        "tool": {"driver": {"name": TOOL_NAME, "version": version, "informationUri": TOOL_URI, "rules": rules}},
        "originalUriBaseIds": {"%SRCROOT%": {"uri": Path.cwd().resolve().as_uri() + "/"}},
        "results": results,
        "invocations": [
            {
                "executionSuccessful": exit_code in (0, 1),
                "exitCode": exit_code,
                "toolExecutionNotifications": [
                    {"level": "error", "message": {"text": n}} for n in notifications
                ],
            }
        ],
    }
    if pack is not None:
        run["properties"] = {"xiryuPack": pack.name, "xiryuPackSource": pack.source, "waivers": waivers_path}
    return {"$schema": SARIF_SCHEMA_URI, "version": SARIF_VERSION, "runs": [run]}


def write_json(path: str, obj: Any) -> None:
    p = Path(path)
    try:
        if p.parent != Path(""):
            p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    except OSError as e:
        raise GuardError(f"cannot write {path}: {e.strerror or e}") from e


def audit_records(pack: Pack, waivers: list[Waiver], findings: list[Finding], waivers_path: str) -> list[dict]:
    now = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    base = {"schema": AUDIT_SCHEMA, "time": now, "pack": pack.name, "waivers_file": waivers_path}
    out: list[dict] = []

    def wrec(w: Waiver) -> dict:
        return {
            "waiver": w.index,
            "target": w.target,
            "check": w.check,
            "reason": w.reason,
            "expires": w.expires.isoformat() if w.expires else None,
        }

    for f in findings:
        if f.status == "WAIVED" and f.waiver is not None:
            out.append({**base, "event": "applied", **wrec(f.waiver), "unit": f.unit, "finding_check": f.check, "entity": f.entity})
        elif f.expired_waiver is not None:
            out.append({**base, "event": "expired_not_applied", **wrec(f.expired_waiver), "unit": f.unit, "finding_check": f.check, "entity": f.entity})
    for w in waivers:
        if w.expired:
            out.append({**base, "event": "expired", **wrec(w)})
        elif w.used == 0:
            out.append({**base, "event": "unused", **wrec(w)})
    return out


# --------------------------------------------------------------------------------- agent output (Issue #36)
# Results that are a verdict for their (unit, check). Any other status of a unit result (ERROR, SPEC ERROR, DOMAIN
# MISMATCH, INCONCLUSIVE, VACUOUS, REJECTED, or one added later) means no verdict (fail closed).
VERDICT_STATUSES = ("VERIFIED", "VIOLATION", "WAIVED")
STATUS_ORDER = ("VERIFIED", "VIOLATION", "WAIVED", "WAIVER EXPIRED", "INCONCLUSIVE", "VACUOUS", "REJECTED",
                "SPEC ERROR", "DOMAIN MISMATCH", "ERROR", "NOT_APPLICABLE")
GUARD_UNMODELED = (
    "properties not in the pack's checks, fields the extractor does not read (docs/guard.en.md), interactions "
    "between units (each unit is checked on its own), files not selected, excluded or skipped, the deployed system "
    "itself; not a proof that the files match what runs"
)


def _is_no_verdict(f: Finding) -> bool:
    return f.status not in VERDICT_STATUSES and f.status not in ("NOT_APPLICABLE", "WAIVER EXPIRED") and f.check != "skipped"


def unit_records(units: list[Unit], findings: list[Finding], selected_files: dict[str, list[str]],
                 skipped: list[tuple[str, str]] = (), *, directory_units: bool = False) -> list[dict]:
    """One record per selected unit. `outcome`: `verdict` (every applicable check VERIFIED / VIOLATION / WAIVED,
    and no file of the unit skipped), `no_verdict` (any other status, e.g. ERROR / SPEC ERROR / DOMAIN MISMATCH /
    INCONCLUSIVE / VACUOUS / REJECTED, no result at all, or a skipped file) or `not_applicable` (no check applies
    and no file skipped). `files_not_applicable`: files of the unit that the extractor did not read.
    `files_skipped`: selected entries in a directory unit's directory that were not read (symbolic link, Helm
    chart, unreadable): the checks of a directory unit combine its files (e.g. a PodDisruptionBudget or a
    NetworkPolicy in another file), so the unit has no verdict without them."""
    by_unit: dict[str, list[Finding]] = {}
    for f in findings:
        by_unit.setdefault(f.unit, []).append(f)
    skipped_in: dict[str, list[str]] = {}
    if directory_units:
        for rel, _why in skipped:
            skipped_in.setdefault(Path(rel).parent.as_posix(), []).append(rel)
    out: list[dict] = []
    for u in units:
        fs = by_unit.get(u.name, [])
        sk = skipped_in.get(u.name, [])
        if sk:
            outcome = "no_verdict"
        elif fs and all(f.status == "NOT_APPLICABLE" for f in fs):
            outcome = "not_applicable"
        elif fs and all(f.status in VERDICT_STATUSES or f.status == "NOT_APPLICABLE" for f in fs):
            outcome = "verdict"
        else:
            outcome = "no_verdict"  # includes a unit without any result (fail closed)
        out.append({
            "unit": u.name,
            "files": list(selected_files.get(u.name, u.labels)),
            "files_not_applicable": list(u.not_applicable),
            "files_skipped": sk,
            "outcome": outcome,
            "exit_code": max([*(f.code for f in fs), *([2] if sk else [])], default=2),
        })
    return out


def guard_scope(pack: Pack, checks: tuple[Check, ...], unit_recs: list[dict], findings: list[Finding], *,
                excluded: int, skipped: int, changed_files: str | None, from_stdin: bool) -> tuple[str, str]:
    """The two halves of the `[xiryu] Scope:` line of a guard run.

    A guard verdict is per unit, per check, bounded, on what the pack's extractor read, under the pack's checks.
    Every unit and file that is not covered by a verdict is counted here (no verdict / not applicable / skipped /
    excluded / waived), and a run in which no unit has a verdict starts with `not a proof`."""
    n = len(unit_recs)
    outcome = {r["unit"]: r["outcome"] for r in unit_recs}
    with_verdict = sum(1 for r in unit_recs if r["outcome"] == "verdict")
    no_verdict = sum(1 for r in unit_recs if r["outcome"] == "no_verdict")
    not_applicable = sum(1 for r in unit_recs if r["outcome"] == "not_applicable")
    nv: dict[str, int] = {}
    for f in findings:
        if _is_no_verdict(f) and f.unit in outcome:
            nv[f.status] = nv.get(f.status, 0) + 1
    with_skip = sum(1 for r in unit_recs if r["files_skipped"])
    nv_parts = [f"{k} {s} result(s)" for s, k in sorted(nv.items(), key=lambda kv: _order_key(kv[0]))]
    if with_skip:
        nv_parts.append(f"{with_skip} unit(s) with a skipped file")
    na_elsewhere = sum(1 for f in findings if f.status == "NOT_APPLICABLE" and outcome.get(f.unit) != "not_applicable")
    na_files = sum(len(r["files_not_applicable"]) for r in unit_recs if r["outcome"] != "not_applicable")
    waived = sum(1 for f in findings if f.status == "WAIVED")
    if pack.extractor == "config_policy":
        bound = "bounded at steps 0 (bmc) on the facts the config_policy extractor read"
    else:
        bound = "on the bounded sql_migration model of the unit's migrations (bmc up to the model's horizon)"
    subset = "" if len(checks) == len(pack.checks) else f", --checks: {len(checks)} of {len(pack.checks)}"
    parts = [
        f"guard pack {pack.name} ({len(checks)} check(s){subset}), per unit, each check {bound}: "
        f"{with_verdict} of {n} selected unit(s) with a verdict on every applicable check",
        f"no verdict: {no_verdict} unit(s)" + (" (" + ", ".join(nv_parts) + ")" if nv_parts else ""),
        f"not applicable: {not_applicable} unit(s)"
        + (f", {na_files} file(s) not read in other units" if na_files else "")
        + (f", {na_elsewhere} check result(s) in other units" if na_elsewhere else ""),
        f"skipped: {skipped} selected file(s) not read (ERROR)",
        f"excluded: {excluded} file(s)",
        f"waived: {waived} violation(s) (those checks do not hold)",
    ]
    if changed_files == "touched":
        parts.append("selection: only units touched by --changed-files")
    elif changed_files == "all":
        parts.append("selection: every selected unit (--changed-files lists a file that changes the check conditions)")
    if from_stdin:
        parts.append("selection: one unit read from stdin")
    scope = "; ".join(parts)
    if with_verdict == 0:
        scope = "not a proof (no unit has a verdict): " + scope
    return scope, GUARD_UNMODELED


def _order_key(status: str) -> tuple[int, str]:
    return (STATUS_ORDER.index(status) if status in STATUS_ORDER else len(STATUS_ORDER), status)


def _waiver_json(w: Waiver | None) -> dict | None:
    if w is None:
        return None
    return {"waiver": w.index, "target": w.target, "check": w.check, "reason": w.reason,
            "expires": w.expires.isoformat() if w.expires else None}


def finding_record(f: Finding) -> dict:
    return {
        "unit": f.unit,
        "check": f.check,
        "entity": f.entity,
        "status": f.status,
        "exit_code": f.code,
        "message": f.message,
        "hint": f.hint or None,
        "location": {"path": f.location[0], "line": f.location[1]} if f.location else None,
        "waiver": _waiver_json(f.waiver),
        "expired_waiver": _waiver_json(f.expired_waiver),
    }


def report_document(pack: Pack, checks: tuple[Check, ...], findings: list[Finding], unit_recs: list[dict], *,
                    code: int, scope: str, unmodeled: str, counts: dict[str, int], excluded: int,
                    skipped: list[tuple[str, str]], nothing_checked: bool, waivers: list[Waiver],
                    waivers_path: str | None, notes: list[str]) -> dict:
    """The `xiryu-guard/v1` document: every selected unit, every skipped file and every (unit, check) result
    (VERIFIED and NOT_APPLICABLE included, unlike the human output without -v)."""
    return {
        "schema": REPORT_SCHEMA,
        "exit_code": code,
        "result": RESULT_LABELS.get(code, "ERROR"),
        "pack": {
            "name": pack.name,
            "source": pack.source,
            "extractor": pack.extractor,
            "format": pack.format if pack.extractor == "config_policy" else None,
            "dialect": pack.dialect if pack.extractor == "sql_migration" else None,
            "unit": pack.unit,
            "checks": [c.id for c in checks],
        },
        "scope": scope,
        "unmodeled": unmodeled,
        "summary": {
            "units_selected": len(unit_recs),
            "units_with_verdict": sum(1 for r in unit_recs if r["outcome"] == "verdict"),
            "units_without_verdict": sum(1 for r in unit_recs if r["outcome"] == "no_verdict"),
            "units_not_applicable": sum(1 for r in unit_recs if r["outcome"] == "not_applicable"),
            "files_skipped": len(skipped),
            "files_excluded": excluded,
            "nothing_checked": nothing_checked,
            "results": {**{s: counts[s] for s in STATUS_ORDER if counts.get(s)}, **{s: n for s, n in counts.items() if s not in STATUS_ORDER}},
        },
        "waivers": None if not waivers_path else {
            "file": waivers_path,
            "total": len(waivers),
            "applied": sum(1 for f in findings if f.status == "WAIVED"),
            "expired": sum(1 for w in waivers if w.expired),
            "unused": sum(1 for w in waivers if not w.expired and w.used == 0),
        },
        "notes": notes,
        "units": unit_recs,
        "skipped": [{"path": rel, "reason": why} for rel, why in skipped],
        "results": [finding_record(f) for f in findings],
        "error": None,
    }


def error_document(message: str) -> dict:
    """`xiryu-guard/v1` for a run that failed before it had a report (invalid pack / waivers / arguments)."""
    return {
        "schema": REPORT_SCHEMA,
        "exit_code": 2,
        "result": "ERROR",
        "pack": None,
        "scope": "not a proof (no verdict)",
        "unmodeled": "everything",
        "summary": None,
        "waivers": None,
        "notes": [],
        "units": [],
        "skipped": [],
        "results": [],
        "error": message,
    }


# --------------------------------------------------------------------------------- CLI
def add_arguments(p) -> None:
    p.add_argument("pack", help="Built-in pack name (k8s, k8s_rbac, compose, terraform, aws_iam, openapi, postgres, mysql) or path to a .toml pack")
    p.add_argument("targets", nargs="*", metavar="target", help="Files or directories to check (default: .)")
    p.add_argument("--from-stdin", action="store_true", help="Read one input from stdin (output of an external extractor/renderer you run yourself)")
    p.add_argument("--stdin-name", default=None, metavar="NAME", help="Path reported for stdin input (SARIF location, waivers); default: stdin")
    p.add_argument("--include", action="append", default=None, metavar="GLOB", help="Replace the pack's include globs (repeatable)")
    p.add_argument("--exclude", action="append", default=[], metavar="GLOB", help="Add an exclude glob (repeatable)")
    p.add_argument("--changed-files", default=None, metavar="FILE", help="Only check units containing a path listed in FILE (one path per line, relative to the working directory)")
    p.add_argument("--checks", default=None, metavar="ID1,ID2", help="Run only these check ids of the pack")
    p.add_argument("--waivers", default=None, metavar="FILE", help=f"Waivers file ({WAIVERS_SCHEMA}): target, check, reason, optional expires")
    p.add_argument("--strict", action="store_true", help="List every waiver decision, and write the waiver audit log (stderr unless --audit-log)")
    p.add_argument("--audit-log", default=None, metavar="PATH", help=f"Write waiver decisions as JSON Lines ({AUDIT_SCHEMA}) to PATH")
    p.add_argument("--sarif", default=None, metavar="PATH", help="Write a SARIF 2.1.0 report to PATH")
    p.add_argument("--releases", default=None, metavar="PATH", help="With --from-stdin and a sql_migration pack: releases manifest (TOML/JSON)")
    p.add_argument("-v", "--verbose", action="store_true", help="Also print units that passed and checks that did not apply")
    p.add_argument("--json", action="store_true",
                   help=f"Print one compact single-line JSON document (schema {REPORT_SCHEMA}) instead of the human output")
    p.add_argument("--json-out", dest="json_out", default=None, metavar="PATH",
                   help="Also write the compact JSON to PATH ('-' = stdout, same as --json)")


def _out(line: str) -> None:
    print(line, flush=True)


def _condition_files(args, pack: Pack, cwd: Path) -> list[tuple[str, Path]]:
    """Files whose change alters the check conditions of every unit (for --changed-files)."""
    out: list[tuple[str, Path]] = []
    if args.waivers:
        out.append(("waivers file", cwd / args.waivers))
    if pack.source.startswith("builtin:"):
        out.append(("pack file", BUILTIN_PACK_DIR / f"{pack.source.split(':', 1)[1]}.toml"))
    else:
        out.append(("pack file", cwd / pack.source))
    return out


def _same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(a.resolve()) == os.path.normcase(b.resolve())
    except (OSError, RuntimeError):
        return False


def run_guard_cli(args, *, version: str) -> int:
    """Run `xiryu guard`; return the exit code. GuardError / XiryuError propagate (exit 2).

    `--json` (or `--json-out -`): stdout carries only the compact `xiryu-guard/v1` line; the human report is
    not printed and anything the pipeline prints goes to stderr. `--json-out PATH` keeps the human report and
    writes the same line to PATH. An error before a report exists (invalid pack, waivers, arguments, missing
    target, nothing selected) leaves stdout empty, as `check --json` does for an unknown domain, but still writes an
    error document to `--json-out PATH` (as `--sarif` does), so that a file from an earlier run is never left in
    place. PATH is first written with an error document ("did not finish"), before anything is checked or printed:
    an unwritable PATH fails the run before a `[guard] Result:` line can be printed."""
    import contextlib

    notifications: list[str] = []
    json_out = getattr(args, "json_out", None)
    to_stdout = bool(getattr(args, "json", False)) or json_out == "-"
    file_out = json_out if json_out not in (None, "-") else None
    try:
        if file_out is not None:
            agent_output.write_json_outputs(
                error_document("guard did not finish: no report was written"), to_stdout=False, file_out=file_out
            )
        if to_stdout:
            with contextlib.redirect_stdout(sys.stderr):
                code, doc = _run_guard(args, version=version, notifications=notifications, out=lambda _line: None)
        else:
            # The human report is collected and printed only when the run has finished (Issue #137): an
            # exception while it is formatted, or while the JSON file is written, leaves no `[guard] Result:`.
            human: list[str] = []
            code, doc = _run_guard(args, version=version, notifications=notifications, out=human.append)
    except BaseException as e:
        if isinstance(e, XiryuError) and args.sarif:
            try:
                write_json(args.sarif, sarif_document(None, [], version=version, exit_code=2, notifications=[_first_line(e)], waivers_path=args.waivers))
            except GuardError:
                pass
        if file_out is not None:
            # Any abort (not only XiryuError): never leave the report of an earlier run at PATH.
            msg = _first_line(e) if isinstance(e, XiryuError) else f"guard aborted ({type(e).__name__}: {_first_line(e)}); no verdict"
            try:
                agent_output.write_json_outputs(error_document(msg), to_stdout=False, file_out=file_out)
            except Exception:  # noqa: BLE001 - the original exception is what is reported
                pass
        raise
    # Outside the handler above: a JSON file that cannot be written is exit 2, but it does not replace the
    # SARIF report of the run that already finished.
    if to_stdout or file_out is not None:
        agent_output.write_json_outputs(doc, to_stdout=to_stdout, file_out=file_out)
    if not to_stdout and human:
        _out("\n".join(human))
    return code


def json_out_from_argv(argv: list[str], command: str = "guard") -> str | None:
    """`--json-out PATH` of a `command` (default `guard`) command line, read without argparse (for a command line
    argparse refused).

    The subcommand is the first token that is not an option. Like argparse, the last `--json-out` wins and a
    unique prefix (`--json-o`) counts; `-` (stdout) and a value that starts with `-` are not a file."""
    pos = next((i for i, t in enumerate(argv) if not t.startswith("-")), None)
    if pos is None or argv[pos] != command:
        return None
    found: str | None = None
    toks = argv[pos + 1:]
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "--":
            break
        name, eq, val = t.partition("=")
        if name.startswith("--json-") and "--json-out".startswith(name):
            if not eq:
                val = toks[i + 1] if i + 1 < len(toks) else ""
                i += 1
            found = val
        i += 1
    if not found or found == "-" or found.startswith("-"):
        return None
    return found


def write_argv_error_document(argv: list[str], message: str) -> None:
    """After argparse refused a `guard` command line: replace `--json-out PATH` with an error document, so that
    a report of an earlier run is not left in place. Best effort; the argparse error is what is reported."""
    path = json_out_from_argv(argv)
    if path is None:
        return
    try:
        agent_output.write_json_outputs(error_document(f"invalid arguments: {_first_line(message)}"),
                                        to_stdout=False, file_out=path)
    except Exception:  # noqa: BLE001
        pass


def _run_guard(args, *, version: str, notifications: list[str], out=_out) -> tuple[int, dict]:
    if args.from_stdin and args.targets:
        raise GuardError("--from-stdin reads one input from stdin; do not also give targets")
    if args.from_stdin and args.changed_files:
        raise GuardError("--changed-files does not apply to --from-stdin")
    if args.stdin_name is not None and not args.from_stdin:
        raise GuardError("--stdin-name requires --from-stdin")
    if args.releases is not None and not args.from_stdin:
        raise GuardError("--releases requires --from-stdin (directory units use the pack's `releases` file name)")
    if args.audit_log and not args.waivers:
        raise GuardError("--audit-log records waiver decisions; give --waivers")
    pack = load_pack(args.pack)
    if args.releases is not None and pack.extractor != "sql_migration":
        raise GuardError("--releases applies to sql_migration packs only")
    if args.stdin_name is not None:
        _text("--stdin-name", args.stdin_name, rx=_GLOB_RE)
    checks = pack.checks
    if args.checks:
        wanted = [c.strip() for c in args.checks.split(",") if c.strip()]
        unknown = [c for c in wanted if c not in {k.id for k in pack.checks}]
        if unknown or not wanted:
            raise GuardError(f"--checks: unknown check id(s) {unknown or [args.checks]} (pack {pack.name}: {', '.join(c.id for c in pack.checks)})")
        checks = tuple(c for c in pack.checks if c.id in wanted)
    today = utc_today()
    waivers = load_waivers(Path(args.waivers), today) if args.waivers else []
    for g in [*(args.include or []), *args.exclude]:
        _text("glob", g, rx=_GLOB_RE)
        glob_regex(g)
    cwd = Path.cwd()

    disc = Discovery()
    notes: list[str] = []
    cond_changed: list[str] = []
    units: list[Unit]
    if args.from_stdin:
        try:
            text = sys.stdin.read()
        except (OSError, UnicodeDecodeError) as e:
            raise GuardError(f"cannot read stdin: {e}") from e
        name = _norm_listed(args.stdin_name) if args.stdin_name else "stdin"
        if not name or name in (".", "..") or name.startswith("/") or name.startswith("../"):
            raise GuardError(f"--stdin-name {args.stdin_name!r}: give a relative name such as charts/app")
        units = [Unit(name, [], [name], stdin_text=text.removeprefix("\ufeff"))]
    else:
        include = tuple(args.include) if args.include else pack.include
        exclude = pack.exclude + tuple(args.exclude)
        disc = discover(args.targets or ["."], include, exclude, cwd, helm_skip=pack.extractor == "config_policy" and pack.format in ("auto", "k8s"))
        units = group_units(pack, disc.files)
        if args.changed_files:
            try:
                listed = Path(args.changed_files).read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError) as e:
                raise GuardError(f"cannot read --changed-files {args.changed_files}: {e}") from e
            quoted = [x for x in listed if x.strip().startswith('"')]
            if quoted:
                raise GuardError(
                    f"--changed-files: quoted path {quoted[0].strip()!r} (git quotes unusual names): write the list with "
                    "`git diff -z --name-only` and convert NUL to newline, or the names cannot be matched"
                )
            changed = {_norm_listed(x) for x in listed if x.strip()}
            # Inputs that change the check conditions of every unit: the waivers file and the pack file. A change
            # to one of them alone (e.g. a removed waiver) must re-check every unit, not select none (fail closed).
            conditions = _condition_files(args, pack, cwd)
            cond_changed = sorted({f"{c} ({what})" for c in changed for what, path in conditions if _same_path(cwd / c, path)})
            if cond_changed:
                notes.append(f"[guard] Changed: {', '.join(cond_changed)} changes the check conditions; every selected unit is re-checked")
            else:
                # A directory unit is selected by any change in its directory, including a deleted manifest and a
                # changed releases manifest: both change the verdict of the files that remain. A changed releases
                # manifest (sql_migration) also re-selects file units of its directory, which read it.
                changed_dirs = {Path(c).parent.as_posix() for c in changed}
                releases_dirs = (
                    {Path(c).parent.as_posix() for c in changed if Path(c).name == pack.releases} if pack.releases else set()
                )

                def touched(rel: str) -> bool:
                    parent = Path(rel).parent.as_posix()
                    return rel in changed or (pack.unit == "directory" and parent in changed_dirs) or parent in releases_dirs

                def under_unreadable(rel: str) -> bool:
                    # Units below an unreadable directory are unknown: keep its error if a change lies below it.
                    return rel in disc.unreadable and any(c == rel or c.startswith(rel.rstrip("/") + "/") for c in changed)

                units = [
                    u for u in units
                    if any(touched(lab) for lab in u.labels) or (pack.unit == "directory" and u.name in changed_dirs)
                ]
                disc.skipped = [(r, why) for r, why in disc.skipped if touched(r) or under_unreadable(r)]
    unit_word = "file" if pack.unit == "file" else "directory"
    out(
        f"[guard] Pack: {pack.name} ({pack.source}; extractor {pack.extractor}"
        + (f", format {pack.format}" if pack.extractor == "config_policy" else f", dialect {pack.dialect or 'manifest/postgres'}")
        + f", unit {unit_word}; {len(checks)} check(s): {', '.join(c.id for c in checks)})"
    )
    for n in notes:
        out(n)
    if not units and not args.changed_files:
        msg = "no input matched the pack's include globs" + (f" ({len(disc.skipped)} skipped, {disc.excluded} excluded)" if disc.skipped or disc.excluded else "")
        raise GuardError(f"{msg}; check the targets, --include/--exclude, or pick another pack")

    findings: list[Finding] = []
    selected_files = {u.name: list(u.labels) for u in units}  # before extraction narrows a unit's labels
    opts = {"stdin_name": args.stdin_name, "releases": Path(args.releases) if args.releases else None}
    findings.extend(evaluate_units(pack, units, checks, opts))
    for rel, why in disc.skipped:
        # A selected file that was not read is not a pass: exclude it explicitly to accept that.
        hint = (
            "make it readable to the user running guard, or exclude it explicitly (--exclude) to accept that it is not checked"
            if rel in disc.unreadable
            else "exclude it explicitly (--exclude or the pack's exclude) to accept that it is not checked, "
            "or render it and pipe it with --from-stdin"
        )
        findings.append(Finding(rel, "skipped", None, "ERROR", f"not checked: {why}", hint, (rel, 1)))
    apply_waivers(pack, findings, waivers)
    for w in waivers:
        if w.expired:
            findings.append(
                Finding(
                    f"waiver #{w.index}",
                    "waiver",
                    None,
                    "WAIVER EXPIRED",
                    f"waiver #{w.index} ({w.target}, {w.check}) expired on {w.expires.isoformat() if w.expires else '?'}: {w.reason}",
                    "fix the finding or renew the waiver with a new reason and expiry date",
                    (_rel(Path(args.waivers), cwd), 1),
                )
            )

    # ---- human output
    by_unit: dict[str, list[Finding]] = {}
    for f in findings:
        by_unit.setdefault(f.unit, []).append(f)
    for uname, fs in by_unit.items():
        for f in fs:
            ent = f" [{f.entity}]" if f.entity else ""
            if f.status == "VIOLATION":
                out(f"[guard] FAIL {uname}: {f.check}{ent}: {f.message}")
                if f.expired_waiver is not None:
                    w = f.expired_waiver
                    out(f"[guard]   waiver #{w.index} for this finding expired on {w.expires.isoformat() if w.expires else '?'}")
                if f.hint:
                    out(f"[guard]   hint: {f.hint}")
            elif f.status == "WAIVER EXPIRED":
                out(f"[guard] FAIL {f.message}")
                out(f"[guard]   hint: {f.hint}")
            elif f.status == "WAIVED":
                if args.strict and f.waiver is not None:
                    w = f.waiver
                    out(
                        f"[guard] WAIVED {uname}: {f.check}{ent}: waiver #{w.index}: {w.reason}"
                        + (f" (expires {w.expires.isoformat()})" if w.expires else " (no expiry)")
                    )
            elif f.status not in ("VERIFIED", "NOT_APPLICABLE"):
                label = f.check if f.check != "extract" else "extract"
                out(f"[guard] {f.status} {uname}: {label}{ent}: {f.message}")
                if f.hint:
                    out(f"[guard]   hint: {f.hint}")
        if args.verbose:
            ok = [f for f in fs if f.status == "VERIFIED"]
            na = [f for f in fs if f.status == "NOT_APPLICABLE"]
            if ok:
                out(f"[guard] ok {uname}: {len(ok)} check(s) VERIFIED")
            for f in na:
                out(f"[guard] n/a {uname}: {f.check}: {f.message}")
    counts: dict[str, int] = {}
    for f in findings:
        counts[f.status] = counts.get(f.status, 0) + 1
    order = ["VERIFIED", "VIOLATION", "WAIVED", "WAIVER EXPIRED", "INCONCLUSIVE", "VACUOUS", "REJECTED", "SPEC ERROR", "DOMAIN MISMATCH", "ERROR", "NOT_APPLICABLE"]
    summary = ", ".join(f"{counts[s]} {s}" for s in order if counts.get(s))
    checked_units = {f.unit for f in findings if f.status != "NOT_APPLICABLE" and f.check not in ("waiver", "skipped")}
    out(
        f"[guard] Summary: {len(units)} unit(s) selected, {len(checked_units)} checked; "
        f"{disc.excluded} file(s) excluded, {len(disc.skipped)} skipped; results: {summary or 'none'}"
    )
    if waivers:
        applied = sum(1 for f in findings if f.status == "WAIVED")
        expired = sum(1 for w in waivers if w.expired)
        unused = sum(1 for w in waivers if not w.expired and w.used == 0)
        out(
            f"[guard] Waivers: {len(waivers)} in {args.waivers}; {applied} finding(s) waived, {expired} expired, {unused} unused"
            + ("" if args.strict else " (--strict lists every waiver decision)")
        )
        if args.strict:
            for w in waivers:
                if not w.expired and w.used == 0:
                    out(f"[guard] UNUSED waiver #{w.index} ({w.target}, {w.check}): {w.reason}")
    if not units and not disc.skipped:
        out("[guard] Nothing to check: no selected unit contains a changed file")
    unit_recs = unit_records(units, findings, selected_files, disc.skipped, directory_units=pack.unit == "directory")
    scope, unmodeled = guard_scope(
        pack, checks, unit_recs, findings, excluded=disc.excluded, skipped=len(disc.skipped),
        changed_files=None if not args.changed_files else ("all" if cond_changed else "touched"),
        from_stdin=bool(args.from_stdin),
    )
    out(agent_output.scope_line(scope, unmodeled))
    code = max([f.code for f in findings], default=0)
    nothing_checked = bool(units and not checked_units and not args.changed_files)
    if nothing_checked:
        # Every selected unit was "not applicable": nothing was verified, so this is not a pass.
        out("[guard] ERROR nothing was checked: no selected input contains anything the pack's extractor models")
        out("[guard]   hint: point the targets at the configuration this pack reads, or pick another pack (-v lists the units)")
        code = max(code, 2)
    out(f"[guard] Result: {RESULT_LABELS.get(code, 'ERROR')}")

    if waivers and (args.strict or args.audit_log):
        recs = audit_records(pack, waivers, findings, args.waivers)
        if args.audit_log:
            try:
                with open(args.audit_log, "a", encoding="utf-8") as fh:
                    for r in recs:
                        fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
            except OSError as e:
                raise GuardError(f"cannot write --audit-log {args.audit_log}: {e.strerror or e}") from e
        else:
            for r in recs:
                print("[guard] AUDIT " + json.dumps(r, ensure_ascii=False, sort_keys=True), file=sys.stderr)
    if args.sarif:
        write_json(args.sarif, sarif_document(pack, findings, version=version, exit_code=code, notifications=notifications, waivers_path=args.waivers))
    doc = report_document(
        pack, checks, findings, unit_recs, code=code, scope=scope, unmodeled=unmodeled, counts=counts,
        excluded=disc.excluded, skipped=disc.skipped, nothing_checked=nothing_checked,
        waivers=waivers, waivers_path=args.waivers, notes=[n.removeprefix("[guard] ") for n in notes],
    )
    return code, doc
