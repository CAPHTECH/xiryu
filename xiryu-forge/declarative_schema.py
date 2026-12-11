"""Schema model, AST dataclasses, template discovery, and TOML schema loader for declarative DSFLs."""
from __future__ import annotations

import copy
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import bmc_compiler as bc
from runner import XiryuError

DOMAINS_DIR = Path(__file__).resolve().parent.parent / "domains"
TEMPLATES_DIR = Path(__file__).resolve().parent / "declarative_templates"
FORGE_DECLARATIVE_PROMPT_PATH = Path(__file__).resolve().parent / "prompts/domain_declarative_system.md"

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DOMAIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

_RESERVED_BASE = frozenset({"not", "and", "or", "next", "unchanged", "true", "false"})
_CLAUSE_KEYWORDS = frozenset(
    {"when", "set", "clear", "inc", "dec", "reset", "record", "clear_record", "do", "havoc", "apply"}
)
_QUEUE_CLAUSE_KEYWORDS = frozenset({"enqueue", "dequeue"})
_BAG_CLAUSE_KEYWORDS = frozenset({"enqueue", "dequeue", "drop", "duplicate"})
_VALID_PARAM_TYPES = frozenset(
    {"state", "flag", "int", "enum", "record", "role", "user", "expr", "state_or_flag", "pool", "queue", "bag"}
)
_VALID_EXPECTS = frozenset({"VERIFIED", "VIOLATION", "VACUOUS", "INCONCLUSIVE", "SPEC ERROR"})
_LOWER_DOMAIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

DEFAULT_LIMITS: dict[str, int] = {
    "max_steps": 64,
    "max_states": 32,
    "max_enums": 16,
    "max_enum_values": 64,
    "max_flags": 32,
    "max_ints": 16,
    "max_int_width": 64,
    "max_roles": 16,
    "max_users": 8,
    "max_records": 4,
    "max_transitions": 128,
    "max_pools": 4,
    "max_pool_size": 8,
    "max_pool_fields": 8,
    "max_queues": 4,
    "max_queue_cap": 6,
    "max_bags": 4,
    "max_bag_cap": 6,
    "max_bag_items": 16,
}

DEFAULT_FEATURES: dict[str, Any] = {
    "state_machine": True,
    "initial_required": True,
    "roles": False,
    "users": False,
    "flags": True,
    "flags_init_false": True,
    "vars": True,
    "ints": True,
    "enums": True,
    "init": True,
    "assume": True,
    "actions": True,
    "raw_trans": False,
    "raw_forbid": True,
    "raw_liveness": True,
    "fairness": True,
    "includes": True,
    "stutter": False,
    "default_fairness": "none",
    "pools": False,
    "queues": False,
    "bags": False,
}

CANONICAL_KEYWORDS: tuple[str, ...] = (
    "mode",
    "steps",
    "states",
    "initial",
    "roles",
    "user",
    "records",
    "flags",
    "var",
    "counter",
    "int",
    "enum",
    "pool",
    "queue",
    "bag",
    "init",
    "assume",
    "rule",
    "deny",
    "transition",
    "action",
    "havoc",
    "apply",
    "trans",
    "forbid",
    "eventually",
    "always_eventually",
    "fair",
    "weak_fair",
    "strong_fair",
    "include",
)

_RENAMEABLE_KEYWORDS_ORDER: tuple[str, ...] = (
    "steps",
    "states",
    "initial",
    "transition",
    "assume",
    "forbid",
)
RENAMEABLE_KEYWORDS: frozenset[str] = frozenset(_RENAMEABLE_KEYWORDS_ORDER)
_NON_RENAMEABLE_KEYWORDS: frozenset[str] = (
    (frozenset(CANONICAL_KEYWORDS) - RENAMEABLE_KEYWORDS)
    | _RESERVED_BASE
    | _CLAUSE_KEYWORDS
    | _QUEUE_CLAUSE_KEYWORDS
    | _BAG_CLAUSE_KEYWORDS
    | frozenset({"forall", "exists", "count", "in", "actor", "has_role", "none", "state", "by"})
)

DEFAULT_EXPLICIT_MAX_STATES = 50_000


# ------------------------------------------------------------------ Schema model
@dataclass(frozen=True)
class PropertyParam:
    name: str
    kind: str


@dataclass(frozen=True)
class PropertyMacro:
    name: str
    kind: str  # "forbid" | "eventually" | "always_eventually" | "assume" | "init"
    params: tuple[PropertyParam, ...]
    optional_when: bool
    distinct_params: tuple[tuple[str, str], ...]
    expr: str = ""
    trigger: str = ""
    goal: str = ""


@dataclass(frozen=True)
class ExprMacro:
    name: str
    params: tuple[PropertyParam, ...]
    distinct_params: tuple[tuple[str, str], ...]
    expr: str


@dataclass(frozen=True)
class EffectMacro:
    name: str
    params: tuple[PropertyParam, ...]
    distinct_params: tuple[tuple[str, str], ...]
    clauses: tuple[str, ...]


@dataclass(frozen=True)
class SchemaExample:
    name: str
    expect: str
    spec: str
    auto_steps: int | None = None
    expect_error: str | None = None


@dataclass(frozen=True)
class DeclarativeSchema:
    path: Path
    name: str
    description: str
    default_mode: str
    allowed_modes: tuple[str, ...]
    default_steps: int
    limits: dict[str, int]
    features: dict[str, Any]
    keywords: dict[str, str]  # canonical -> surface keyword
    surface_to_canonical: dict[str, str]  # active surface keyword -> canonical
    properties: dict[str, PropertyMacro]
    own_properties: tuple[str, ...]
    defaults_assumes: tuple[str, ...]
    defaults_forbids: tuple[str, ...]
    defaults_fair: tuple[str, ...]
    examples: tuple[SchemaExample, ...]
    expr_macros: dict[str, ExprMacro] = field(default_factory=dict)
    own_expr_macros: tuple[str, ...] = ()
    effect_macros: dict[str, EffectMacro] = field(default_factory=dict)
    own_effect_macros: tuple[str, ...] = ()


# ------------------------------------------------------------------ Discovery
def list_declarative_templates() -> list[tuple[str, Path]]:
    if not TEMPLATES_DIR.is_dir():
        return []
    return sorted((p.stem, p) for p in TEMPLATES_DIR.glob("*.toml") if p.is_file())


def is_declarative_domain(target: str, domains_dir: Path = DOMAINS_DIR) -> Path | None:
    """Resolve `target` to a declarative `.toml` schema path, or None if it refers to a Python DSFL."""
    if not target:
        return None
    p = Path(target)
    looks_like_path = target.endswith(".toml") or "/" in target or os.sep in target
    # A bare name resolves against the checkout first (`domains/<name>/`, then the bundled templates), so a
    # file or directory in the current directory that happens to be named `config_policy` / `sql_migration`
    # cannot replace the bundled DSFL (the native binary also resolves names before the CWD; it tries the template
    # before `domains/<name>/domain.toml`, which differs only if `domains/` has a template's name). Only a name that is
    # neither falls back to `./<name>/domain.toml`; give an explicit path (`./x`, `x.toml`) to use a local one.
    if not looks_like_path and _DOMAIN_NAME_RE.fullmatch(target):
        dom_toml = domains_dir / target / "domain.toml"
        if dom_toml.is_file():
            return dom_toml
        if (domains_dir / target).exists():
            return None
        tmpl = TEMPLATES_DIR / f"{target}.toml"
        if tmpl.is_file():
            return tmpl
    if looks_like_path or p.exists():
        if p.is_dir():
            dom_toml = p / "domain.toml"
            if dom_toml.is_file():
                return dom_toml
            # Existing directory with Python DSFL files -> let Python DSFL handle it.
            return None
        if p.suffix == ".toml":
            return p
        return None
    return None


def resolve_declarative_schema(
    target: str,
    flag_name: str = "--domain",
) -> DeclarativeSchema:
    """Resolve a domain name or `.toml` path to a loaded `DeclarativeSchema`, rejecting Python DSFLs."""
    if any((ord(c) < 32 and c not in "\t\n\r") or ord(c) == 127 for c in target):
        raise XiryuError(f"`{flag_name}` must not contain control characters")
    schema_path = is_declarative_domain(target)
    if schema_path is None:
        if (DOMAINS_DIR / target).is_dir() or Path(target).is_dir():
            raise XiryuError(
                f"`{flag_name}` received Python DSFL {target!r}; "
                f"`{flag_name}` supports declarative .toml DSFLs only"
            )
        raise XiryuError(
            f"unknown domain {target!r}; `{flag_name}` supports declarative .toml DSFLs only"
        )
    return load_declarative_schema(schema_path)


def _spec_err(msg: str, line_no: int | None = None, file: str | None = None) -> bc.XrySpecError:
    if line_no is not None:
        loc = f"{file}:{line_no}" if file else f"line {line_no}"
        return bc.XrySpecError(f"{loc}: {msg}")
    if file:
        return bc.XrySpecError(f"{file}: {msg}")
    return bc.XrySpecError(msg)


@dataclass(frozen=True)
class _Tok:
    kind: str  # IDENT | INT | OP | LPAREN | RPAREN | LBRACK | RBRACK | DOT | COLON | COMMA
    text: str
    start: int = 0
    end: int = 0


_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(<->|->|==|!=|<=|>=|[()\[\].:,+\-<>!@])"
    r"|([0-9]+)"
    r"|([A-Za-z_][A-Za-z0-9_]*)"
    r")"
)


def _tokenize_expr(expr: str, ln: int | None, fn: str | None) -> list[_Tok]:
    toks: list[_Tok] = []
    pos = 0
    n = len(expr)
    while pos < n:
        if expr[pos].isspace():
            pos += 1
            continue
        m = _TOKEN_RE.match(expr, pos)
        if not m or m.end() == pos:
            raise _spec_err(f"unexpected character {expr[pos]!r} in expression {expr!r}", ln, fn)
        op, num, ident = m.group(1), m.group(2), m.group(3)
        if op is not None:
            kind_map = {
                "(": "LPAREN",
                ")": "RPAREN",
                "[": "LBRACK",
                "]": "RBRACK",
                ".": "DOT",
                ":": "COLON",
                ",": "COMMA",
            }
            toks.append(_Tok(kind_map.get(op, "OP"), op, m.start(1), m.end()))
        elif num is not None:
            toks.append(_Tok("INT", num, m.start(2), m.end()))
        else:
            assert ident is not None
            toks.append(_Tok("IDENT", ident, m.start(3), m.end()))
        pos = m.end()
    return toks


def _parse_transition_clauses(
    body: str,
    ln: int | None,
    fn: str | None,
    *,
    container_kws: frozenset[str] = frozenset(),
    havoc_kw: str | None = "havoc",
    apply_kw: str | None = "apply",
) -> tuple[dict[str, str], list[tuple[str, str]], list[str]]:
    """Split `<when|set|clear|inc|dec|reset|record|clear_record|do|havoc|apply|enqueue|dequeue|drop|duplicate> ...` clauses at paren depth 0."""
    # Find spans of clause keywords separated by whitespace outside parentheses.
    allowed_kws = (
        (_CLAUSE_KEYWORDS - {"havoc", "apply"})
        | ({havoc_kw} if havoc_kw is not None else set())
        | ({apply_kw} if apply_kw is not None else set())
        | container_kws
    )
    spans: list[tuple[int, int, str]] = []
    depth = 0
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "(":
            depth += 1
            i += 1
        elif ch == ")" and depth > 0:
            depth -= 1
            i += 1
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            j = i
            while j < n and (body[j].isalnum() or body[j] == "_"):
                j += 1
            word = body[i:j]
            prev_ok = i == 0 or body[i - 1].isspace()
            next_ok = j < n and body[j].isspace()
            if prev_ok and next_ok and word in allowed_kws:
                spans.append((i, j, word))
            i = j
        else:
            i += 1

    clauses: dict[str, str] = {}
    container_ops: list[tuple[str, str]] = []
    apply_calls: list[str] = []
    if not spans:
        if body.strip():
            raise _spec_err(f"unrecognized trailing transition clause: {body.strip()!r}", ln, fn)
        return clauses, container_ops, apply_calls
    if body[: spans[0][0]].strip():
        raise _spec_err(f"unexpected text before `{spans[0][2]}`: {body[: spans[0][0]].strip()!r}", ln, fn)
    for idx, (_s, e, kw) in enumerate(spans):
        nxt_start = spans[idx + 1][0] if idx + 1 < len(spans) else n
        val = body[e:nxt_start].strip()
        if not val:
            raise _spec_err(f"`{kw}` clause cannot be empty", ln, fn)
        if kw in container_kws:
            container_ops.append((kw, val))
        elif apply_kw is not None and kw == apply_kw:
            apply_calls.append(val)
        else:
            norm_kw = "havoc" if havoc_kw is not None and kw == havoc_kw else kw
            if norm_kw in clauses:
                raise _spec_err(f"duplicate `{kw}` clause in transition", ln, fn)
            clauses[norm_kw] = val
    return clauses, container_ops, apply_calls


def _active_directives(features: dict[str, Any]) -> set[str]:
    active = {"mode", "steps"}
    if features["includes"]:
        active.add("include")
    if features["state_machine"]:
        active.update({"states", "initial"})
    if features["roles"]:
        active.update({"roles", "deny"})
    if features["users"]:
        active.update({"user", "records"})
    if features["flags"]:
        active.add("flags")
    if features["vars"]:
        active.add("var")
    if features["ints"]:
        active.update({"counter", "int"})
    if features["enums"]:
        active.add("enum")
    if features["init"]:
        active.add("init")
    if features["assume"]:
        active.update({"assume", "rule"})
    if features["actions"]:
        if features["state_machine"]:
            active.add("transition")
        active.add("action")
    if features["raw_trans"]:
        active.add("trans")
    if features["raw_forbid"]:
        active.add("forbid")
    if features["raw_liveness"]:
        active.update({"eventually", "always_eventually"})
    if features["fairness"]:
        active.update({"fair", "weak_fair", "strong_fair"})
    if features["pools"]:
        active.add("pool")
    if features["queues"]:
        active.add("queue")
    if features["bags"]:
        active.add("bag")
    return active


def _resolve_extends_path(ext: str, cur_dir: Path) -> Path:
    if not ext or not isinstance(ext, str):
        raise XiryuError(f"`domain.extends` must be a non-empty string, got {ext!r}")
    if "/" not in ext and not ext.endswith(".toml") and _DOMAIN_NAME_RE.fullmatch(ext):
        tmpl = TEMPLATES_DIR / f"{ext}.toml"
        if tmpl.is_file():
            return tmpl
    cand = (cur_dir / ext).resolve()
    if cand.is_dir():
        cand = cand / "domain.toml"
    return cand


def _read_raw_toml_merged(
    schema_path: Path, visited: list[Path]
) -> tuple[dict[str, Any], bool, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    resolved = schema_path.resolve()
    if resolved in visited:
        chain = " -> ".join(str(p) for p in [*visited, resolved])
        raise XiryuError(f"circular `extends` in declarative schema: {chain}")
    try:
        raw_bytes = schema_path.read_bytes()
    except OSError as e:
        raise XiryuError(f"cannot read declarative schema {schema_path}: {e.strerror or e}") from e
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except UnicodeDecodeError as e:
        raise XiryuError(f"declarative schema {schema_path} is not UTF-8 ({e.reason})") from e
    except tomllib.TOMLDecodeError as e:
        raise XiryuError(f"invalid TOML in {schema_path}: {e}") from e

    allowed_top = {"domain", "limits", "features", "keywords", "properties", "exprs", "effects", "defaults", "examples"}
    extra_top = sorted(set(data) - allowed_top)
    if extra_top:
        raise XiryuError(f"{schema_path}: unknown top-level section(s): {', '.join(extra_top)}")

    def _own_table_keys(sec: str) -> tuple[str, ...]:
        tbl = data.get(sec)
        if tbl is None:
            return ()
        if not isinstance(tbl, dict):
            raise XiryuError(f"{schema_path}: `[{sec}]` must be a table")
        return tuple(tbl.keys())

    own_prop_names = _own_table_keys("properties")
    own_expr_names = _own_table_keys("exprs")
    own_effect_names = _own_table_keys("effects")

    dom_tbl = data.get("domain")
    if not isinstance(dom_tbl, dict):
        raise XiryuError(f"{schema_path}: missing required `[domain]` table")
    ext = dom_tbl.get("extends")
    if ext is None:
        return copy.deepcopy(data), False, own_prop_names, own_expr_names, own_effect_names

    parent_path = _resolve_extends_path(ext, schema_path.parent)
    parent_data, _, _, _, _ = _read_raw_toml_merged(parent_path, [*visited, resolved])

    merged = copy.deepcopy(parent_data)
    # Do NOT inherit parent's [[examples]] when child extends a template/parent.
    merged["examples"] = copy.deepcopy(data.get("examples", []))

    child_dom = {k: v for k, v in dom_tbl.items() if k != "extends"}
    parent_dom = merged.setdefault("domain", {})
    if "default_mode" in child_dom and "allowed_modes" not in child_dom:
        existing_allowed = parent_dom.get("allowed_modes", [parent_dom.get("default_mode", "bmc")])
        if child_dom["default_mode"] not in existing_allowed:
            parent_dom["allowed_modes"] = [child_dom["default_mode"], *existing_allowed]
    parent_dom.update(copy.deepcopy(child_dom))

    for tbl_key in ("limits", "features", "keywords"):
        if tbl_key in data:
            if not isinstance(data[tbl_key], dict):
                raise XiryuError(f"{schema_path}: `[{tbl_key}]` must be a table")
            merged.setdefault(tbl_key, {}).update(copy.deepcopy(data[tbl_key]))

    for sec in ("properties", "exprs", "effects"):
        if sec in data:
            if not isinstance(data[sec], dict):
                raise XiryuError(f"{schema_path}: `[{sec}]` must be a table")
            merged_sec = merged.setdefault(sec, {})
            for mname, mspec in data[sec].items():
                merged_sec[mname] = copy.deepcopy(mspec)

    if "defaults" in data:
        if not isinstance(data["defaults"], dict):
            raise XiryuError(f"{schema_path}: `[defaults]` must be a table")
        mdef = merged.setdefault("defaults", {})
        for dk, dv in data["defaults"].items():
            if not isinstance(dv, list):
                raise XiryuError(f"{schema_path}: `defaults.{dk}` must be a list of strings")
            mdef[dk] = [*mdef.get(dk, []), *dv]

    return merged, True, own_prop_names, own_expr_names, own_effect_names


def _parse_macro_params_and_distinct(
    schema_path: Path,
    section_label: str,
    raw_spec: dict[str, Any],
    *,
    allow_when: bool = False,
) -> tuple[tuple[PropertyParam, ...], tuple[tuple[str, str], ...], set[str]]:
    raw_params = raw_spec.get("params", [])
    if not isinstance(raw_params, list):
        raise XiryuError(f"{schema_path}: `{section_label}.params` must be a list")
    params: list[PropertyParam] = []
    param_names: set[str] = set()
    for rp in raw_params:
        if not isinstance(rp, dict) or not isinstance(rp.get("name"), str) or not _IDENT_RE.fullmatch(rp["name"]):
            raise XiryuError(f"{schema_path}: invalid param in `{section_label}`: {rp!r}")
        pt = rp.get("type")
        if pt not in _VALID_PARAM_TYPES:
            raise XiryuError(f"{schema_path}: invalid param type {pt!r} in `{section_label}`")
        if rp["name"] in param_names or (allow_when and rp["name"] == "when"):
            raise XiryuError(f"{schema_path}: duplicate param name {rp['name']!r} in `{section_label}`")
        param_names.add(rp["name"])
        params.append(PropertyParam(rp["name"], pt))

    raw_distinct = raw_spec.get("distinct_params", [])
    if not isinstance(raw_distinct, list):
        raise XiryuError(f"{schema_path}: `{section_label}.distinct_params` must be a list")
    distinct_pairs: list[tuple[str, str]] = []
    for pair in raw_distinct:
        if not isinstance(pair, list) or len(pair) != 2 or not all(x in param_names for x in pair):
            raise XiryuError(f"{schema_path}: invalid `distinct_params` entry {pair!r} in `{section_label}`")
        distinct_pairs.append((pair[0], pair[1]))

    return tuple(params), tuple(distinct_pairs), param_names


_TMPL_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(\{[^{}]+\})"
    r"|(<->|->|=>|==|!=|<=|>=|[()\[\].:,+\-<>!@])"
    r"|([0-9]+)"
    r"|([A-Za-z_][A-Za-z0-9_]*)"
    r")"
)
_CONTAINER_ATTR_NAMES = frozenset({"len", "empty", "full", "head", "contains", "has", "count"})
_MACRO_QUANT_BAD_BVS = _RESERVED_BASE | frozenset(
    {"in", "forall", "exists", "count", "actor", "none", "has_role", "state"}
)


def _scan_template_tokens(tmpl: str, err_fn: Any) -> list[_Tok]:
    toks: list[_Tok] = []
    pos = 0
    n = len(tmpl)
    pdepth = 0
    bdepth = 0
    while pos < n:
        if tmpl[pos].isspace():
            pos += 1
            continue
        m = _TMPL_TOKEN_RE.match(tmpl, pos)
        if not m or m.end() == pos:
            raise err_fn(f"unexpected character {tmpl[pos]!r} in template {tmpl!r}")
        ph, op, num, ident = m.group(1), m.group(2), m.group(3), m.group(4)
        if ph is not None:
            toks.append(_Tok("PH", ph[1:-1], m.start(1), m.end()))
        elif op is not None:
            kind_map = {
                "(": "LPAREN",
                ")": "RPAREN",
                "[": "LBRACK",
                "]": "RBRACK",
                ".": "DOT",
                ":": "COLON",
                ",": "COMMA",
            }
            kind = kind_map.get(op, "OP")
            if kind == "LPAREN":
                pdepth += 1
            elif kind == "RPAREN":
                pdepth -= 1
                if pdepth < 0:
                    raise err_fn(f"unmatched ')' in template {tmpl!r}")
            elif kind == "LBRACK":
                bdepth += 1
            elif kind == "RBRACK":
                bdepth -= 1
                if bdepth < 0:
                    raise err_fn(f"unmatched ']' in template {tmpl!r}")
            toks.append(_Tok(kind, op, m.start(2), m.end()))
        elif num is not None:
            toks.append(_Tok("INT", num, m.start(3), m.end()))
        else:
            assert ident is not None
            toks.append(_Tok("IDENT", ident, m.start(4), m.end()))
        pos = m.end()
    if pdepth != 0:
        raise err_fn(f"unclosed '(' in template {tmpl!r}")
    if bdepth != 0:
        raise err_fn(f"unclosed '[' in template {tmpl!r}")
    return toks


def _validate_template_quantifiers_and_dots(
    toks: list[_Tok],
    tmpl: str,
    *,
    is_parameterized: bool,
    err_fn: Any,
) -> None:
    def _walk(lo: int, hi: int, bound_set: frozenset[str]) -> None:
        k = lo
        while k < hi:
            t = toks[k]
            if (
                t.kind == "IDENT"
                and t.text in ("forall", "exists", "count")
                and (k == 0 or toks[k - 1].kind != "DOT")
                and k + 1 < hi
                and toks[k + 1].kind == "LPAREN"
            ):
                if (
                    k + 5 >= hi
                    or toks[k + 2].kind != "IDENT"
                    or toks[k + 3].kind != "IDENT"
                    or toks[k + 3].text != "in"
                    or toks[k + 4].kind not in ("IDENT", "PH")
                    or toks[k + 5].kind != "COLON"
                ):
                    raise err_fn(f"invalid `{t.text}(...)` quantifier header in template {tmpl!r}")
                bv = toks[k + 2].text
                if "__" in bv:
                    raise err_fn(f"`{t.text}` bound variable {bv!r} must not contain '__' in template {tmpl!r}")
                if bv in _MACRO_QUANT_BAD_BVS:
                    raise err_fn(f"`{t.text}` bound variable {bv!r} is reserved in template {tmpl!r}")
                if bv in bound_set:
                    raise err_fn(f"`{t.text}` bound variable {bv!r} shadows an enclosing bound variable in {tmpl!r}")
                depth = 1
                close_idx = k + 2
                while close_idx < hi and depth > 0:
                    if toks[close_idx].kind == "LPAREN":
                        depth += 1
                    elif toks[close_idx].kind == "RPAREN":
                        depth -= 1
                        if depth == 0:
                            break
                    close_idx += 1
                if depth != 0 or close_idx >= hi:
                    raise err_fn(f"unclosed `{t.text}(...)` in template {tmpl!r}")
                _walk(k + 6, close_idx, bound_set | {bv})
                k = close_idx + 1
                continue

            if (
                is_parameterized
                and t.kind == "IDENT"
                and t.text != "next"
                and t.text not in bound_set
                and (k == 0 or toks[k - 1].kind != "DOT" or (k >= 2 and toks[k - 2].kind == "IDENT" and toks[k - 2].text == "next"))
                and k + 2 < hi
                and toks[k + 1].kind == "DOT"
                and toks[k + 2].kind == "IDENT"
                and toks[k + 2].text not in _CONTAINER_ATTR_NAMES
            ):
                raise err_fn(
                    f"unbound identifier {t.text!r} in `{t.text}.{toks[k + 2].text}` inside parameterized template {tmpl!r}"
                )
            k += 1

    _walk(0, len(toks), frozenset())


def _is_bound_var_ref_token(
    toks: list[_Tok],
    k: int,
    bound_names: set[str] | dict[str, str],
    non_bv_lhs: set[str] = frozenset(),
) -> bool:
    """Return True iff `toks[k]` (known to be IDENT in `bound_names`) is a lexical reference to that bound pool var."""
    if k + 1 < len(toks) and toks[k + 1].kind == "DOT":
        if k >= 1 and toks[k - 1].kind == "DOT":
            return (
                k >= 2
                and toks[k - 2].kind == "IDENT"
                and toks[k - 2].text == "next"
                and not (k >= 3 and toks[k - 3].kind == "DOT")
            )
        return True
    if k >= 1 and toks[k - 1].kind == "DOT":
        return False
    if k >= 1 and toks[k - 1].kind == "IDENT" and toks[k - 1].text in ("in", "has_role"):
        return False
    if (
        k >= 3
        and toks[k - 1].kind == "LPAREN"
        and toks[k - 2].kind == "IDENT"
        and toks[k - 2].text in ("contains", "has", "count")
        and toks[k - 3].kind == "DOT"
    ):
        return False
    if k >= 1 and toks[k - 1].kind == "OP" and toks[k - 1].text in ("==", "!="):
        if k < 2 or (k >= 3 and toks[k - 3].kind == "DOT"):
            return False
        lhs = toks[k - 2]
        if lhs.kind == "PH":
            return True
        if lhs.kind == "IDENT":
            if non_bv_lhs:
                return lhs.text not in non_bv_lhs
            return lhs.text in bound_names
        return False
    return True


def _alpha_rename_template(tmpl: str, alloc_fresh: Any) -> str:
    """Alpha-rename every quantifier bound variable inside `tmpl` BEFORE `{param}` substitution."""
    toks = _scan_template_tokens(tmpl, lambda msg: XiryuError(msg))
    replacements: dict[int, str] = {}

    def _walk(lo: int, hi: int, env: dict[str, str]) -> None:
        k = lo
        while k < hi:
            t = toks[k]
            if (
                t.kind == "IDENT"
                and t.text in ("forall", "exists", "count")
                and (k == 0 or toks[k - 1].kind != "DOT")
                and k + 5 < hi
                and toks[k + 1].kind == "LPAREN"
                and toks[k + 2].kind == "IDENT"
                and toks[k + 3].kind == "IDENT"
                and toks[k + 3].text == "in"
                and toks[k + 4].kind in ("IDENT", "PH")
                and toks[k + 5].kind == "COLON"
            ):
                depth = 1
                close_idx = k + 2
                while close_idx < hi and depth > 0:
                    if toks[close_idx].kind == "LPAREN":
                        depth += 1
                    elif toks[close_idx].kind == "RPAREN":
                        depth -= 1
                        if depth == 0:
                            break
                    close_idx += 1
                fresh_bv = alloc_fresh()
                orig_bv = toks[k + 2].text
                replacements[k + 2] = fresh_bv
                sub_env = dict(env)
                sub_env[orig_bv] = fresh_bv
                _walk(k + 6, close_idx, sub_env)
                k = close_idx + 1
                continue
            if t.kind == "IDENT" and t.text in env and _is_bound_var_ref_token(toks, k, env):
                replacements[k] = env[t.text]
            k += 1

    _walk(0, len(toks), {})
    if not replacements:
        return tmpl
    out_parts: list[str] = []
    last_end = 0
    for idx in sorted(replacements):
        tok = toks[idx]
        out_parts.append(tmpl[last_end : tok.start])
        out_parts.append(replacements[idx])
        last_end = tok.end
    out_parts.append(tmpl[last_end:])
    return "".join(out_parts)


def _check_macro_template(
    schema_path: Path,
    section_label: str,
    field_name: str,
    tmpl: Any,
    allowed_placeholders: set[str],
    *,
    is_parameterized: bool = False,
) -> str:
    if not isinstance(tmpl, str) or not tmpl.strip():
        raise XiryuError(f"{schema_path}: `{section_label}.{field_name}` must be a non-empty string")
    for ph in re.findall(r"\{([^{}]+)\}", tmpl):
        if ph not in allowed_placeholders:
            raise XiryuError(
                f"{schema_path}: `{section_label}.{field_name}` references unknown placeholder {{{ph}}}"
            )
    stripped_ph = re.sub(r"\{[^{}]+\}", "", tmpl)
    if "{" in stripped_ph or "}" in stripped_ph:
        raise XiryuError(f"{schema_path}: `{section_label}.{field_name}` contains invalid brace placeholder")
    toks = _scan_template_tokens(
        tmpl, lambda msg: XiryuError(f"{schema_path}: invalid `{section_label}.{field_name}`: {msg}")
    )
    _validate_template_quantifiers_and_dots(
        toks,
        tmpl,
        is_parameterized=is_parameterized,
        err_fn=lambda msg: XiryuError(f"{schema_path}: invalid `{section_label}.{field_name}`: {msg}"),
    )
    return tmpl


def _check_all_params_referenced(
    schema_path: Path,
    section_label: str,
    param_names: set[str],
    templates: tuple[str, ...],
) -> None:
    if not param_names:
        return
    used_phs = {ph for t in templates for ph in re.findall(r"\{([^{}]+)\}", t)}
    missing = sorted(param_names - used_phs)
    if missing:
        raise XiryuError(
            f"{schema_path}: `{section_label}` declares unused parameter(s) {', '.join(repr(m) for m in missing)} "
            f"(did you forget `{{{missing[0]}}}` braces?)"
        )


def _validate_macro_name(
    schema_path: Path,
    kind_label: str,
    mname: str,
    forbidden_names: set[str],
) -> None:
    if not _IDENT_RE.fullmatch(mname):
        raise XiryuError(f"{schema_path}: invalid {kind_label} macro name {mname!r}")
    if "__" in mname:
        raise XiryuError(f"{schema_path}: {kind_label} macro {mname!r} must not contain '__'")
    if mname in forbidden_names:
        raise XiryuError(
            f"{schema_path}: {kind_label} macro {mname!r} collides with reserved or directive keyword {mname!r}"
        )


def _check_macro_cycles(schema_path: Path, kind_label: str, deps: dict[str, list[str]]) -> None:
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []

    def dfs(node: str) -> None:
        st = state.get(node, 0)
        if st == 2:
            return
        if st == 1:
            idx = stack.index(node)
            chain = " -> ".join([*stack[idx:], node])
            raise XiryuError(f"{schema_path}: cyclic {kind_label} macro reference: {chain}")
        state[node] = 1
        stack.append(node)
        for nxt in deps.get(node, ()):
            dfs(nxt)
        stack.pop()
        state[node] = 2

    for name in deps:
        if state.get(name, 0) == 0:
            dfs(name)


def _extract_expr_macro_refs(
    schema_path: Path,
    ename: str,
    expr_tmpl: str,
    expr_macro_names: set[str],
) -> list[str]:
    sanitized = re.sub(r"\{[^{}]+\}", "__ph__", expr_tmpl)
    try:
        toks = _tokenize_expr(sanitized, None, str(schema_path))
    except bc.XrySpecError as e:
        raise XiryuError(f"{schema_path}: invalid `[exprs.{ename}].expr`: {e}") from e
    refs: list[str] = []
    for i, tok in enumerate(toks):
        if tok.kind != "IDENT" or tok.text not in expr_macro_names:
            continue
        prev = toks[i - 1] if i > 0 else None
        if prev is not None:
            if prev.kind == "DOT":
                continue
            if prev.kind == "OP" and prev.text in ("==", "!="):
                continue
            if prev.kind == "IDENT" and prev.text in ("has_role", "in"):
                continue
            if (
                prev.kind == "LPAREN"
                and i >= 2
                and toks[i - 2].kind == "IDENT"
                and toks[i - 2].text in ("forall", "exists", "count")
            ):
                continue
        if tok.text not in refs:
            refs.append(tok.text)
    return refs


def _split_balanced_call(text: str) -> tuple[str, list[str]] | None:
    """Split `<ident>` or `<ident>(arg1, ...)` returning `(name, raw_args)`, or None on syntax error."""
    s = text.strip()
    m = _IDENT_RE.match(s)
    if not m:
        return None
    name = m.group(0)
    rest = s[m.end() :].strip()
    if not rest:
        return name, []
    if not rest.startswith("("):
        return None
    depth = 0
    brack_depth = 0
    args: list[str] = []
    arg_start = 1
    i = 0
    n = len(rest)
    while i < n:
        ch = rest[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                if brack_depth != 0:
                    return None
                if rest[i + 1 :].strip():
                    return None
                inner = rest[1:i].strip()
                if not inner:
                    return name, []
                last = rest[arg_start:i].strip()
                if not last:
                    return None
                args.append(last)
                return name, args
            if depth < 0:
                return None
        elif ch == "[":
            brack_depth += 1
        elif ch == "]":
            if brack_depth == 0:
                return None
            brack_depth -= 1
        elif ch == "," and depth == 1 and brack_depth == 0:
            part = rest[arg_start:i].strip()
            if not part:
                return None
            args.append(part)
            arg_start = i + 1
        i += 1
    return None


def _extract_effect_macro_refs(
    schema_path: Path,
    efname: str,
    clauses: tuple[str, ...],
    effect_macro_names: set[str],
    container_kws: frozenset[str],
    havoc_kw: str | None,
    apply_kw: str | None,
) -> list[str]:
    refs: list[str] = []
    any_clause = False
    for cl in clauses:
        sanitized = re.sub(r"\{[^{}]+\}", "__ph__", cl)
        try:
            parsed_cl, parsed_cops, parsed_applies = _parse_transition_clauses(
                sanitized,
                None,
                str(schema_path),
                container_kws=container_kws,
                havoc_kw=havoc_kw,
                apply_kw=apply_kw,
            )
        except bc.XrySpecError as e:
            raise XiryuError(f"{schema_path}: invalid `[effects.{efname}]` clauses: {e}") from e
        if parsed_cl or parsed_cops or parsed_applies:
            any_clause = True
        for ac in parsed_applies:
            parsed_call = _split_balanced_call(ac)
            if parsed_call is None:
                raise XiryuError(
                    f"{schema_path}: invalid `{apply_kw or 'apply'}` call {ac!r} in `[effects.{efname}]`"
                )
            target = parsed_call[0]
            if target not in effect_macro_names:
                raise XiryuError(
                    f"{schema_path}: `[effects.{efname}]` references unknown effect macro {target!r}"
                )
            if target not in refs:
                refs.append(target)
    if not any_clause:
        raise XiryuError(f"{schema_path}: `[effects.{efname}].clauses` contains no valid clauses")
    return refs


def load_declarative_schema(schema_path: Path) -> DeclarativeSchema:
    raw, _inherited, own_props, own_exprs, own_effects = _read_raw_toml_merged(schema_path, [])
    dom = raw.get("domain", {})
    name = dom.get("name")
    if not isinstance(name, str) or not _IDENT_RE.fullmatch(name):
        raise XiryuError(f"{schema_path}: `domain.name` must match [A-Za-z_][A-Za-z0-9_]*, got {name!r}")
    desc = dom.get("description", "")
    if not isinstance(desc, str):
        raise XiryuError(f"{schema_path}: `domain.description` must be a string")

    default_mode = dom.get("default_mode", "bmc")
    if default_mode not in bc.MODES:
        raise XiryuError(f"{schema_path}: `domain.default_mode` must be one of {', '.join(bc.MODES)}")
    allowed_modes_raw = dom.get("allowed_modes", [default_mode])
    if (
        not isinstance(allowed_modes_raw, list)
        or not allowed_modes_raw
        or not all(isinstance(m, str) and m in bc.MODES for m in allowed_modes_raw)
    ):
        raise XiryuError(f"{schema_path}: `domain.allowed_modes` must list valid modes")
    if default_mode not in allowed_modes_raw:
        raise XiryuError(f"{schema_path}: `domain.default_mode` ({default_mode}) must be in `allowed_modes`")
    default_steps = dom.get("default_steps", 1 if default_mode in ("ltl", "ltl_complete") else 5)
    if not isinstance(default_steps, int) or isinstance(default_steps, bool) or default_steps < 0:
        raise XiryuError(f"{schema_path}: `domain.default_steps` must be a non-negative integer")

    limits = dict(DEFAULT_LIMITS)
    raw_limits = raw.get("limits", {})
    if not isinstance(raw_limits, dict):
        raise XiryuError(f"{schema_path}: `[limits]` must be a table")
    for lk, lv in raw_limits.items():
        if lk not in DEFAULT_LIMITS:
            raise XiryuError(f"{schema_path}: unknown `[limits]` key {lk!r}")
        if not isinstance(lv, int) or isinstance(lv, bool) or lv < 0:
            raise XiryuError(f"{schema_path}: `limits.{lk}` must be a non-negative integer")
        limits[lk] = lv
    if limits["max_enum_values"] > bc.MAX_DOMAIN_VALUES:
        raise XiryuError(f"{schema_path}: `limits.max_enum_values` cannot exceed {bc.MAX_DOMAIN_VALUES}")
    if limits["max_int_width"] > bc.MAX_DOMAIN_VALUES:
        raise XiryuError(f"{schema_path}: `limits.max_int_width` cannot exceed {bc.MAX_DOMAIN_VALUES}")

    features = dict(DEFAULT_FEATURES)
    raw_feat = raw.get("features", {})
    if not isinstance(raw_feat, dict):
        raise XiryuError(f"{schema_path}: `[features]` must be a table")
    for fk, fv in raw_feat.items():
        if fk not in DEFAULT_FEATURES:
            raise XiryuError(f"{schema_path}: unknown `[features]` key {fk!r}")
        if fk == "default_fairness":
            if fv not in ("none", "weak", "strong"):
                raise XiryuError(f"{schema_path}: `features.default_fairness` must be 'none', 'weak', or 'strong'")
        elif not isinstance(fv, bool):
            raise XiryuError(f"{schema_path}: `features.{fk}` must be a boolean")
        features[fk] = fv

    keywords = {k: k for k in CANONICAL_KEYWORDS}
    raw_kw = raw.get("keywords", {})
    if not isinstance(raw_kw, dict):
        raise XiryuError(f"{schema_path}: `[keywords]` must be a table")
    allowed_kw_s = ", ".join(_RENAMEABLE_KEYWORDS_ORDER)
    for kk, kv in raw_kw.items():
        if kk not in RENAMEABLE_KEYWORDS:
            if kk in CANONICAL_KEYWORDS:
                raise XiryuError(
                    f"{schema_path}: `[keywords]` cannot rename `{kk}`; "
                    f"allowed renameable keywords: {allowed_kw_s}"
                )
            raise XiryuError(
                f"{schema_path}: unknown `[keywords]` key {kk!r}; "
                f"allowed renameable keywords: {allowed_kw_s}"
            )
        if not isinstance(kv, str) or not _IDENT_RE.fullmatch(kv):
            raise XiryuError(f"{schema_path}: `keywords.{kk}` must be a valid identifier, got {kv!r}")
        if "__" in kv:
            raise XiryuError(f"{schema_path}: `keywords.{kk}` ({kv!r}) must not contain '__'")
        if kv in _NON_RENAMEABLE_KEYWORDS or (kv != kk and kv in RENAMEABLE_KEYWORDS):
            raise XiryuError(
                f"{schema_path}: `keywords.{kk}` cannot be renamed to structural/reserved keyword {kv!r}"
            )
        keywords[kk] = kv

    active = _active_directives(features)
    surface_to_canonical: dict[str, str] = {}
    for canon in sorted(active):
        surf = keywords[canon]
        if surf in surface_to_canonical:
            other = surface_to_canonical[surf]
            raise XiryuError(f"{schema_path}: duplicate surface keyword {surf!r} for `{other}` and `{canon}`")
        surface_to_canonical[surf] = canon
    havoc_surf = keywords["havoc"]
    apply_surf = keywords["apply"]

    properties: dict[str, PropertyMacro] = {}
    raw_props = raw.get("properties", {})
    if not isinstance(raw_props, dict):
        raise XiryuError(f"{schema_path}: `[properties]` must be a table")
    for pname, pspec in raw_props.items():
        if not _IDENT_RE.fullmatch(pname):
            raise XiryuError(f"{schema_path}: invalid property macro name {pname!r}")
        if pname in surface_to_canonical:
            raise XiryuError(
                f"{schema_path}: property macro {pname!r} collides with directive keyword {pname!r}"
            )
        if not isinstance(pspec, dict):
            raise XiryuError(f"{schema_path}: `[properties.{pname}]` must be a table")
        pkind = pspec.get("kind")
        if pkind not in ("forbid", "eventually", "always_eventually", "assume", "init"):
            raise XiryuError(
                f"{schema_path}: `[properties.{pname}].kind` must be "
                "'forbid', 'eventually', 'always_eventually', 'assume', or 'init'"
            )
        opt_when = pspec.get("optional_when", False)
        if not isinstance(opt_when, bool):
            raise XiryuError(f"{schema_path}: `[properties.{pname}].optional_when` must be boolean")
        params_t, distinct_t, param_names = _parse_macro_params_and_distinct(
            schema_path, f"[properties.{pname}]", pspec, allow_when=opt_when
        )
        allowed_placeholders = set(param_names) | ({"when"} if opt_when else set())

        if pkind in ("forbid", "eventually", "assume", "init"):
            expr_t = _check_macro_template(
                schema_path,
                f"[properties.{pname}]",
                "expr",
                pspec.get("expr"),
                allowed_placeholders,
                is_parameterized=bool(param_names),
            )
            _check_all_params_referenced(schema_path, f"[properties.{pname}]", param_names, (expr_t,))
            properties[pname] = PropertyMacro(pname, pkind, params_t, opt_when, distinct_t, expr=expr_t)
        else:
            trig_t = _check_macro_template(
                schema_path,
                f"[properties.{pname}]",
                "trigger",
                pspec.get("trigger"),
                allowed_placeholders,
                is_parameterized=bool(param_names),
            )
            goal_t = _check_macro_template(
                schema_path,
                f"[properties.{pname}]",
                "goal",
                pspec.get("goal"),
                allowed_placeholders,
                is_parameterized=bool(param_names),
            )
            _check_all_params_referenced(schema_path, f"[properties.{pname}]", param_names, (trig_t, goal_t))
            properties[pname] = PropertyMacro(
                pname, pkind, params_t, opt_when, distinct_t, trigger=trig_t, goal=goal_t
            )

    macro_forbidden_names = (
        set(_RESERVED_BASE)
        | set(_CLAUSE_KEYWORDS)
        | set(_QUEUE_CLAUSE_KEYWORDS)
        | set(_BAG_CLAUSE_KEYWORDS)
        | set(CANONICAL_KEYWORDS)
        | set(surface_to_canonical)
        | ({havoc_surf} if havoc_surf is not None else set())
        | ({apply_surf} if apply_surf is not None else set())
        | {"forall", "exists", "count", "in", "actor", "has_role", "none"}
        | ({"state"} if features["state_machine"] else set())
    )

    expr_macros: dict[str, ExprMacro] = {}
    raw_exprs = raw.get("exprs", {})
    if not isinstance(raw_exprs, dict):
        raise XiryuError(f"{schema_path}: `[exprs]` must be a table")
    for ename, espec in raw_exprs.items():
        _validate_macro_name(schema_path, "expression", ename, macro_forbidden_names)
        if ename in properties:
            raise XiryuError(f"{schema_path}: expression macro {ename!r} collides with `[properties.{ename}]`")
        if not isinstance(espec, dict):
            raise XiryuError(f"{schema_path}: `[exprs.{ename}]` must be a table")
        extra_keys = sorted(set(espec) - {"params", "expr", "distinct_params"})
        if extra_keys:
            raise XiryuError(f"{schema_path}: unknown key(s) in `[exprs.{ename}]`: {', '.join(extra_keys)}")
        params_t, distinct_t, param_names = _parse_macro_params_and_distinct(
            schema_path, f"[exprs.{ename}]", espec
        )
        expr_t = _check_macro_template(
            schema_path, f"[exprs.{ename}]", "expr", espec.get("expr"), param_names, is_parameterized=bool(param_names)
        )
        _check_all_params_referenced(schema_path, f"[exprs.{ename}]", param_names, (expr_t,))
        expr_macros[ename] = ExprMacro(ename, params_t, distinct_t, expr_t)

    effect_macros: dict[str, EffectMacro] = {}
    raw_effects = raw.get("effects", {})
    if not isinstance(raw_effects, dict):
        raise XiryuError(f"{schema_path}: `[effects]` must be a table")
    for efname, efspec in raw_effects.items():
        _validate_macro_name(schema_path, "effect", efname, macro_forbidden_names)
        if efname in properties:
            raise XiryuError(f"{schema_path}: effect macro {efname!r} collides with `[properties.{efname}]`")
        if efname in expr_macros:
            raise XiryuError(f"{schema_path}: effect macro {efname!r} collides with `[exprs.{efname}]`")
        if not isinstance(efspec, dict):
            raise XiryuError(f"{schema_path}: `[effects.{efname}]` must be a table")
        extra_keys = sorted(set(efspec) - {"params", "clauses", "distinct_params"})
        if extra_keys:
            raise XiryuError(f"{schema_path}: unknown key(s) in `[effects.{efname}]`: {', '.join(extra_keys)}")
        params_t, distinct_t, param_names = _parse_macro_params_and_distinct(
            schema_path, f"[effects.{efname}]", efspec
        )
        raw_clauses = efspec.get("clauses")
        if isinstance(raw_clauses, str):
            clause_list = [raw_clauses]
        elif isinstance(raw_clauses, list) and raw_clauses:
            clause_list = raw_clauses
        else:
            raise XiryuError(
                f"{schema_path}: `[effects.{efname}].clauses` must be a non-empty string or non-empty list of strings"
            )
        checked_clauses = tuple(
            _check_macro_template(
                schema_path, f"[effects.{efname}]", "clauses", c, param_names, is_parameterized=bool(param_names)
            )
            for c in clause_list
        )
        _check_all_params_referenced(schema_path, f"[effects.{efname}]", param_names, checked_clauses)
        effect_macros[efname] = EffectMacro(efname, params_t, distinct_t, checked_clauses)

    if expr_macros:
        expr_names = set(expr_macros)
        expr_deps = {
            ename: _extract_expr_macro_refs(schema_path, ename, em.expr, expr_names)
            for ename, em in expr_macros.items()
        }
        _check_macro_cycles(schema_path, "expression", expr_deps)

    if effect_macros:
        active_ckws: frozenset[str] = frozenset(
            (_QUEUE_CLAUSE_KEYWORDS if features["queues"] else frozenset())
            | (_BAG_CLAUSE_KEYWORDS if features["bags"] else frozenset())
        )
        effect_names = set(effect_macros)
        effect_deps = {
            efname: _extract_effect_macro_refs(
                schema_path,
                efname,
                efm.clauses,
                effect_names,
                active_ckws,
                havoc_surf,
                apply_surf,
            )
            for efname, efm in effect_macros.items()
        }
        _check_macro_cycles(schema_path, "effect", effect_deps)

    raw_defs = raw.get("defaults", {})
    if not isinstance(raw_defs, dict):
        raise XiryuError(f"{schema_path}: `[defaults]` must be a table")
    extra_defs = sorted(set(raw_defs) - {"assumes", "forbids", "fair"})
    if extra_defs:
        raise XiryuError(f"{schema_path}: unknown `[defaults]` key(s): {', '.join(extra_defs)}")

    def _read_str_list(key: str) -> tuple[str, ...]:
        val = raw_defs.get(key, [])
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise XiryuError(f"{schema_path}: `defaults.{key}` must be a list of strings")
        return tuple(val)

    def_assumes = _read_str_list("assumes")
    def_forbids = _read_str_list("forbids")
    def_fair = _read_str_list("fair")

    examples_raw = raw.get("examples", [])
    if not isinstance(examples_raw, list):
        raise XiryuError(f"{schema_path}: `[[examples]]` must be a list of tables")
    examples: list[SchemaExample] = []
    seen_ex: set[str] = set()
    for i, ex in enumerate(examples_raw):
        if not isinstance(ex, dict):
            raise XiryuError(f"{schema_path}: examples[{i}] must be a table")
        ename = ex.get("name")
        expect = ex.get("expect")
        espec = ex.get("spec")
        auto_st = ex.get("auto_steps")
        exp_err = ex.get("expect_error")
        if not isinstance(ename, str) or not ename or ename in seen_ex:
            raise XiryuError(f"{schema_path}: examples[{i}] needs a unique non-empty `name`")
        seen_ex.add(ename)
        if expect not in _VALID_EXPECTS:
            raise XiryuError(
                f"{schema_path}: example {ename!r} `expect` must be one of {', '.join(sorted(_VALID_EXPECTS))}"
            )
        if not isinstance(espec, str):
            raise XiryuError(f"{schema_path}: example {ename!r} `spec` must be a string")
        if auto_st is not None:
            if isinstance(auto_st, bool) or not isinstance(auto_st, int) or auto_st < 0:
                raise XiryuError(f"{schema_path}: example {ename!r} `auto_steps` must be a non-negative integer")
        if exp_err is not None:
            if expect != "SPEC ERROR":
                raise XiryuError(f"{schema_path}: example {ename!r} `expect_error` is only valid when expect = 'SPEC ERROR'")
            if not isinstance(exp_err, str) or not exp_err:
                raise XiryuError(f"{schema_path}: example {ename!r} `expect_error` must be a non-empty string")
        examples.append(SchemaExample(ename, expect, espec, auto_st, exp_err))

    return DeclarativeSchema(
        path=schema_path,
        name=name,
        description=desc,
        default_mode=default_mode,
        allowed_modes=tuple(allowed_modes_raw),
        default_steps=default_steps,
        limits=limits,
        features=features,
        keywords=keywords,
        surface_to_canonical=surface_to_canonical,
        properties=properties,
        own_properties=own_props,
        defaults_assumes=def_assumes,
        defaults_forbids=def_forbids,
        defaults_fair=def_fair,
        examples=tuple(examples),
        expr_macros=expr_macros,
        own_expr_macros=own_exprs,
        effect_macros=effect_macros,
        own_effect_macros=own_effects,
    )


# ------------------------------------------------------------------ AST (Domain Spec)
@dataclass(frozen=True)
class IntExpr:
    pass


@dataclass(frozen=True)
class IConst(IntExpr):
    value: int


@dataclass(frozen=True)
class IVar(IntExpr):
    name: str
    is_next: bool = False


@dataclass(frozen=True)
class INeg(IntExpr):
    sub: IntExpr


@dataclass(frozen=True)
class IBin(IntExpr):
    op: str  # "+" | "-"
    lhs: IntExpr
    rhs: IntExpr


@dataclass(frozen=True)
class BoolExpr:
    pass


@dataclass(frozen=True)
class BConst(BoolExpr):
    value: bool


@dataclass(frozen=True)
class StateEq(BoolExpr):
    state: str
    positive: bool = True
    is_next: bool = False


@dataclass(frozen=True)
class BoolRef(BoolExpr):
    name: str
    positive: bool = True
    is_next: bool = False


@dataclass(frozen=True)
class EnumEq(BoolExpr):
    var: str
    value: str
    positive: bool = True
    is_next: bool = False


@dataclass(frozen=True)
class EnumEqEnum(BoolExpr):
    var1: str
    var2: str
    positive: bool = True
    is_next1: bool = False
    is_next2: bool = False


@dataclass(frozen=True)
class RecEqUser(BoolExpr):
    slot: str
    user: str  # user name or "none"
    positive: bool = True
    is_next: bool = False


@dataclass(frozen=True)
class RecEqRec(BoolExpr):
    slot1: str
    slot2: str
    positive: bool = True
    is_next1: bool = False
    is_next2: bool = False


@dataclass(frozen=True)
class RecHasRole(BoolExpr):
    slot: str
    role: str
    positive: bool = True
    is_next: bool = False


@dataclass(frozen=True)
class ActorEqSlot(BoolExpr):
    slot: str
    positive: bool = True


@dataclass(frozen=True)
class IntCmp(BoolExpr):
    op: str  # "==" | "!=" | "<" | "<=" | ">" | ">="
    lhs: IntExpr
    rhs: IntExpr


@dataclass(frozen=True)
class UnchangedExpr(BoolExpr):
    names: tuple[str, ...]  # domain variable names (incl. "state")


@dataclass(frozen=True)
class FairAction:
    action_name: str


@dataclass(frozen=True)
class FairExpr:
    expr: BoolExpr


@dataclass(frozen=True)
class FairImp:
    enabled: BoolExpr
    taken: BoolExpr


@dataclass(frozen=True)
class BNot(BoolExpr):
    sub: BoolExpr


@dataclass(frozen=True)
class BAnd(BoolExpr):
    items: tuple[BoolExpr, ...]


@dataclass(frozen=True)
class BOr(BoolExpr):
    items: tuple[BoolExpr, ...]


@dataclass(frozen=True)
class BImp(BoolExpr):
    lhs: BoolExpr
    rhs: BoolExpr


@dataclass(frozen=True)
class BIff(BoolExpr):
    lhs: BoolExpr
    rhs: BoolExpr


@dataclass(frozen=True)
class VarDecl:
    domain_name: str
    xry_name: str
    kind: str  # "state" | "flag" | "var" | "counter" | "int" | "enum" | "record"
    values: tuple = ()  # for state/enum/record: domain strings; for counter/int: tuple(range(lo, hi+1))
    xry_values: tuple = ()  # corresponding xry value names (or ints)
    is_internal: bool = False
    is_container_internal: bool = False


@dataclass(frozen=True)
class ActionDef:
    xry_name: str
    label: str
    guard: BoolExpr
    effect: BoolExpr
    modified: tuple[str, ...]  # xry var names modified by this action
    is_stutter: bool = False


@dataclass(frozen=True)
class PoolFieldDef:
    name: str
    kind: str  # "bool" | "enum" | "int"
    values: tuple = ()  # enum: str values; int: (lo, hi); bool: ()
    default: Any = None  # None | bool | str | int


@dataclass(frozen=True)
class PoolDef:
    name: str
    size: int
    fields: tuple[PoolFieldDef, ...]
    field_map: dict[str, PoolFieldDef]


@dataclass(frozen=True)
class QueueDef:
    name: str
    cap: int
    items: tuple[str, ...]


@dataclass(frozen=True)
class BagDef:
    name: str
    cap: int
    items: tuple[str, ...]


@dataclass(frozen=True)
class TransitionMeta:
    name: str
    roles: tuple[str, ...]
    raw_guard: BoolExpr
    action_names: tuple[str, ...]  # expanded non-denied concrete xry actions


@dataclass
class DeclarativeSpec:
    schema: DeclarativeSchema
    mode: str
    steps: int
    decls: tuple[VarDecl, ...]
    decl_by_domain: dict[str, VarDecl]
    states: tuple[str, ...]
    initial_state: str | None
    roles: tuple[str, ...]
    users: dict[str, tuple[str, ...]]  # user -> roles tuple
    records: tuple[str, ...]
    inits: tuple[BoolExpr, ...]
    assumes: tuple[BoolExpr, ...]
    raw_trans: tuple[BoolExpr, ...]
    actions: tuple[ActionDef, ...]
    forbids: tuple[BoolExpr, ...]
    eventuallies: tuple[BoolExpr, ...]
    always_eventuallies: tuple[tuple[BoolExpr, BoolExpr], ...]
    fairs: tuple[FairAction | FairExpr, ...]
    weak_fairs: tuple[FairAction | FairImp, ...]
    strong_fairs: tuple[FairAction | FairImp, ...]
    used_macros: tuple[str, ...] = ()
    used_expr_macros: tuple[str, ...] = ()
    used_effect_macros: tuple[str, ...] = ()
