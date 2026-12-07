"""Declarative TOML-based Domain-Specific Formal Languages (DSFLs) for xiryu.

Lets projects define custom domain DSLs in a single zero-dependency `.toml` file
(optional template inheritance via `extends`, strict limits, custom keywords, reusable
safety/liveness property macros, and inline `[[examples]]`) with zero untrusted Python
execution.

Every verification invocation parses and desugars the declarative spec once in a shared
frontend (`parse_declarative_spec`), then lowers the resulting `DeclarativeSpec` AST via
two backend emitters inside this module:
  - Path A (`emit_xry`): lowers to `.xry` IR -> `bmc_compiler` -> CaDiCaL -> `xiryu-kernel`.
  - Path B (`build_semantics`): lowers directly to `domain_tv.BSemantics` JSON data.
Every spec runs kernel-certified 1-step translation validation (`domain_tv.validate_translation`)
plus budgeted explicit-state cross-checking (`explore`, `explore_induction`, `explore_ltl`),
supporting all four `.xry` modes (`bmc`, `induction`, `ltl`, `ltl_complete`), fairness
(`fair`, `weak_fair`, `strong_fair`), `--auto-steps`, and `include`.
Because Path A and Path B share the frontend parser and desugaring passes, 1-step TV and
explicit search establish backend equivalence (`.xry` vs `BSemantics`), while frontend/schema
intent is checked by `domain check` examples and macro mutation checks.
"""
from __future__ import annotations

import copy
import difflib
import itertools
import math
import os
import re
import shlex
import time
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import bmc_compiler as bc
import domain_tv
import runner
from runner import XiryuError, _read_input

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
    if _DOMAIN_NAME_RE.fullmatch(target):
        dom_toml = domains_dir / target / "domain.toml"
        if dom_toml.is_file():
            return dom_toml
        if (domains_dir / target).exists():
            return None
        tmpl = TEMPLATES_DIR / f"{target}.toml"
        if tmpl.is_file():
            return tmpl
    return None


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


def _rename_caller_bound_vars_in_arg(
    arg_str: str,
    rename_map: dict[str, str],
    non_bv_lhs: set[str],
    ln: int | None,
    fn: str | None,
) -> str:
    if not rename_map:
        return arg_str
    toks = _tokenize_expr(arg_str, ln, fn)
    replacements: dict[int, str] = {}

    def _walk(lo: int, hi: int, shadowed: frozenset[str]) -> None:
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
                _walk(k + 6, close_idx, shadowed | {toks[k + 2].text})
                k = close_idx + 1
                continue
            if (
                t.kind == "IDENT"
                and t.text in rename_map
                and t.text not in shadowed
                and _is_bound_var_ref_token(toks, k, rename_map, non_bv_lhs)
            ):
                replacements[k] = rename_map[t.text]
            k += 1

    _walk(0, len(toks), frozenset())
    if not replacements:
        return arg_str
    out_parts: list[str] = []
    last_end = 0
    for idx in sorted(replacements):
        tok = toks[idx]
        out_parts.append(arg_str[last_end : tok.start])
        out_parts.append(replacements[idx])
        last_end = tok.end
    out_parts.append(arg_str[last_end:])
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


# ------------------------------------------------------------------ Helpers
class _RangeError(bc.XrySpecError):
    """Out-of-bounds integer literal in a direct comparison; never swallowed by backtracking."""


def _spec_err(msg: str, line_no: int | None = None, file: str | None = None) -> bc.XrySpecError:
    if line_no is not None:
        loc = f"{file}:{line_no}" if file else f"line {line_no}"
        return bc.XrySpecError(f"{loc}: {msg}")
    if file:
        return bc.XrySpecError(f"{file}: {msg}")
    return bc.XrySpecError(msg)


def _reject_double_underscore(name: str, what: str, ln: int | None, fn: str | None) -> None:
    if "__" in name:
        raise _spec_err(f"{what} {name!r} must not contain '__' (reserved for internal lowered names)", ln, fn)


def _did_you_mean(word: str, candidates: Any) -> str:
    matches = difflib.get_close_matches(word, list(candidates), n=1, cutoff=0.6)
    return f" (did you mean '{matches[0]}'?)" if matches else ""


def _strip_line_comment(raw: str) -> str:
    """Strip `# ...` comment from a single `.dsl` source line."""
    idx = raw.find("#")
    return raw[:idx] if idx >= 0 else raw


def _resolve_includes(
    text: str,
    include_kw: str,
    allow_includes: bool,
    base_dir: Path | None,
    source_name: str | None,
) -> list[bc.SourceLine]:
    root_base = base_dir.resolve() if base_dir is not None else None
    active: list[Path] = []
    if root_base is not None and source_name is not None:
        active.append((root_base / source_name).resolve())
    seen_done: set[Path] = set()

    def display_name(p: Path) -> str:
        if root_base is not None:
            try:
                return os.path.relpath(p, root_base)
            except ValueError:
                pass
        return str(p)

    def walk(cur_text: str, cur_dir: Path | None, cur_file: str | None) -> list[bc.SourceLine]:
        out: list[bc.SourceLine] = []
        for line_no, raw in enumerate(bc.split_spec_lines(cur_text, cur_file), start=1):
            code = _strip_line_comment(raw).strip()
            if code == include_kw or (
                code.startswith(include_kw) and code[len(include_kw)].isspace()
            ):
                if not allow_includes:
                    raise _spec_err(f"`{include_kw}` is disabled in this domain", line_no, cur_file)
                arg = code[len(include_kw):].strip()
                if not arg:
                    raise _spec_err(f"`{include_kw}` needs a file path: `{include_kw} <path>`", line_no, cur_file)
                if cur_dir is None:
                    raise _spec_err(f"`{include_kw}` requires a file-backed spec", line_no, cur_file)
                target = (cur_dir / arg).resolve()
                if target in active:
                    chain = " -> ".join(display_name(p) for p in [*active, target])
                    raise _spec_err(f"circular {include_kw}: {chain}", line_no, cur_file)
                if target in seen_done:
                    continue
                try:
                    raw_bytes = target.read_bytes()
                except OSError as e:
                    raise _spec_err(f"cannot include {arg!r}: {e.strerror or e}", line_no, cur_file) from e
                try:
                    inc_text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as e:
                    raise _spec_err(f"cannot include {arg!r}: not UTF-8 text ({e.reason})", line_no, cur_file) from e
                active.append(target)
                try:
                    out.extend(walk(inc_text, target.parent, display_name(target)))
                finally:
                    active.pop()
                seen_done.add(target)
            else:
                out.append(bc.SourceLine(cur_file, line_no, raw))
        return out

    return walk(text, base_dir, source_name)


# ------------------------------------------------------------------ Expression Parser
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


_COUNT_AT_LEAST_MAX_TERMS = 50_000


def _at_least_bool(bs: list[BoolExpr], m: int, err_fn: Any) -> BoolExpr:
    if m <= 0:
        return BConst(True)
    if m > len(bs):
        return BConst(False)
    if m == 1:
        return bs[0] if len(bs) == 1 else BOr(tuple(bs))
    if m == len(bs):
        return bs[0] if len(bs) == 1 else BAnd(tuple(bs))
    if math.comb(len(bs), m) > _COUNT_AT_LEAST_MAX_TERMS:
        raise err_fn(f"`count(...)` threshold {m} of {len(bs)} exceeds combinatorial expansion limit")
    terms = [BAnd(tuple(bs[i] for i in comb)) for comb in itertools.combinations(range(len(bs)), m)]
    return terms[0] if len(terms) == 1 else BOr(tuple(terms))


def _desugar_count(conds: list[BoolExpr], op: str, target: int, err_fn: Any) -> BoolExpr:
    true_cnt = sum(1 for c in conds if isinstance(c, BConst) and c.value)
    rem = [c for c in conds if not isinstance(c, BConst)]
    k = target - true_cnt
    n = len(rem)
    if n == 0:
        return BConst(_cmp_int_domain(op, 0, k))
    if op == ">=":
        return _at_least_bool(rem, k, err_fn)
    if op == ">":
        return _at_least_bool(rem, k + 1, err_fn)
    if op == "<=":
        if k < 0:
            return BConst(False)
        if k >= n:
            return BConst(True)
        if k == 0:
            nots = [BNot(b) for b in rem]
            return nots[0] if len(nots) == 1 else BAnd(tuple(nots))
        return BNot(_at_least_bool(rem, k + 1, err_fn))
    if op == "<":
        return _desugar_count(rem, "<=", k - 1, err_fn)
    if op == "==":
        if k < 0 or k > n:
            return BConst(False)
        if k == 0:
            nots = [BNot(b) for b in rem]
            return nots[0] if len(nots) == 1 else BAnd(tuple(nots))
        if k == n:
            return rem[0] if n == 1 else BAnd(tuple(rem))
        return BAnd((_at_least_bool(rem, k, err_fn), BNot(_at_least_bool(rem, k + 1, err_fn))))
    if op == "!=":
        if k < 0 or k > n:
            return BConst(True)
        return BNot(_desugar_count(rem, "==", k, err_fn))
    raise ValueError(f"unknown comparison op {op!r}")


_FLIP_CMP = {"==": "==", "!=": "!=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}


def _resolve_target_ref_name(
    tok: str,
    what: str,
    pools: dict[str, PoolDef],
    bound_vars: dict[str, tuple[str, int]],
    ln: int | None,
    fn: str | None,
) -> str:
    if "." not in tok and "[" not in tok:
        if not _IDENT_RE.fullmatch(tok):
            raise _spec_err(f"invalid identifier {tok!r} in `{what}`", ln, fn)
        _reject_double_underscore(tok, f"`{what}` target", ln, fn)
        return tok
    m_idx = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\[\s*(-?\d+)\s*\]\.([A-Za-z_][A-Za-z0-9_]*)", tok)
    if m_idx:
        pname, idx_val, fname = m_idx.group(1), int(m_idx.group(2)), m_idx.group(3)
        if pname not in pools:
            raise _spec_err(f"`{what}`: unknown pool {pname!r}" + _did_you_mean(pname, pools), ln, fn)
        pool = pools[pname]
        if idx_val < 0 or idx_val >= pool.size:
            raise _spec_err(f"`{what}`: pool {pname!r} index {idx_val} out of bounds 0..{pool.size - 1}", ln, fn)
        if fname not in pool.field_map:
            raise _spec_err(
                f"`{what}`: unknown field {fname!r} on pool {pname!r}" + _did_you_mean(fname, pool.field_map), ln, fn
            )
        return f"{pname}__{idx_val}__{fname}"
    m_bnd = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)", tok)
    if m_bnd:
        vname, fname = m_bnd.group(1), m_bnd.group(2)
        if vname not in bound_vars:
            raise _spec_err(f"`{what}`: unknown bound variable {vname!r}", ln, fn)
        pname, slot_idx = bound_vars[vname]
        pool = pools[pname]
        if fname not in pool.field_map:
            raise _spec_err(
                f"`{what}`: unknown field {fname!r} on pool {pname!r}" + _did_you_mean(fname, pool.field_map), ln, fn
            )
        return f"{pname}__{slot_idx}__{fname}"
    raise _spec_err(f"invalid variable reference {tok!r} in `{what}`", ln, fn)


def _validate_macro_args(
    mname: str,
    params: tuple[PropertyParam, ...],
    distinct_params: tuple[tuple[str, str], ...],
    raw_args: list[str],
    *,
    decl_by_domain: dict[str, VarDecl],
    states: set[str],
    roles: set[str],
    users: set[str],
    records: set[str],
    pools: dict[str, PoolDef],
    queues: dict[str, QueueDef],
    bags: dict[str, BagDef],
    bound_vars: dict[str, tuple[str, int]],
    parse_expr_fn: Any,
    allow_slot_refs: bool,
    ln: int | None,
    fn: str | None,
) -> dict[str, str]:
    if len(raw_args) != len(params):
        if not params:
            raise _spec_err(f"`{mname}` takes 0 arguments", ln, fn)
        expected = ", ".join(f"<{p.name}>" for p in params)
        raise _spec_err(f"`{mname}` expects arguments `{expected}`", ln, fn)

    def _resolve_typed_var(arg: str, expected_kinds: tuple[str, ...], label: str) -> str:
        if allow_slot_refs and ("." in arg or "[" in arg):
            dn = _resolve_target_ref_name(arg, mname, pools, bound_vars, ln, fn)
            d = decl_by_domain.get(dn)
            if d is None or d.kind not in expected_kinds:
                raise _spec_err(f"`{mname}`: unknown {label} {arg!r}", ln, fn)
            return arg
        _reject_double_underscore(arg, f"`{mname}` {label}", ln, fn)
        d = decl_by_domain.get(arg)
        if d is None or d.kind not in expected_kinds or d.is_internal:
            cands = [k for k, v in decl_by_domain.items() if v.kind in expected_kinds and not v.is_internal]
            raise _spec_err(f"`{mname}`: unknown {label} {arg!r}" + _did_you_mean(arg, cands), ln, fn)
        return arg

    subs: dict[str, str] = {}
    for p, arg in zip(params, raw_args):
        if p.kind == "state":
            if arg not in states:
                raise _spec_err(f"`{mname}`: unknown state {arg!r}" + _did_you_mean(arg, states), ln, fn)
            subs[p.name] = arg
        elif p.kind == "flag":
            subs[p.name] = _resolve_typed_var(arg, ("flag", "var"), "flag/bool")
        elif p.kind == "int":
            subs[p.name] = _resolve_typed_var(arg, ("counter", "int"), "int/counter")
        elif p.kind == "enum":
            subs[p.name] = _resolve_typed_var(arg, ("enum",), "enum")
        elif p.kind == "record":
            if arg not in records:
                raise _spec_err(f"`{mname}`: unknown record slot {arg!r}" + _did_you_mean(arg, records), ln, fn)
            subs[p.name] = arg
        elif p.kind == "role":
            if arg not in roles:
                raise _spec_err(f"`{mname}`: unknown role {arg!r}" + _did_you_mean(arg, roles), ln, fn)
            subs[p.name] = arg
        elif p.kind == "user":
            if arg not in users:
                raise _spec_err(f"`{mname}`: unknown user {arg!r}" + _did_you_mean(arg, users), ln, fn)
            subs[p.name] = arg
        elif p.kind == "pool":
            if arg in pools:
                subs[p.name] = arg
            elif allow_slot_refs and arg in bound_vars:
                subs[p.name] = arg
            elif allow_slot_refs and (m_idx := re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\[\s*(-?\d+)\s*\]", arg)):
                pname, idx_val = m_idx.group(1), int(m_idx.group(2))
                if pname not in pools:
                    raise _spec_err(f"`{mname}`: unknown pool {pname!r}" + _did_you_mean(pname, pools), ln, fn)
                pool = pools[pname]
                if idx_val < 0 or idx_val >= pool.size:
                    raise _spec_err(
                        f"`{mname}`: pool {pname!r} index {idx_val} out of bounds 0..{pool.size - 1}", ln, fn
                    )
                subs[p.name] = arg
            else:
                cands = set(pools) | (set(bound_vars) if allow_slot_refs else set())
                raise _spec_err(f"`{mname}`: unknown pool {arg!r}" + _did_you_mean(arg, cands), ln, fn)
        elif p.kind == "queue":
            if arg not in queues:
                raise _spec_err(f"`{mname}`: unknown queue {arg!r}" + _did_you_mean(arg, queues), ln, fn)
            subs[p.name] = arg
        elif p.kind == "bag":
            if arg not in bags:
                raise _spec_err(f"`{mname}`: unknown bag {arg!r}" + _did_you_mean(arg, bags), ln, fn)
            subs[p.name] = arg
        elif p.kind == "state_or_flag":
            if arg.startswith("state:"):
                st_name = arg[6:]
                if st_name not in states:
                    raise _spec_err(f"`{mname}`: unknown state {st_name!r}" + _did_you_mean(st_name, states), ln, fn)
                subs[p.name] = f"(state == {st_name})"
            elif arg.startswith("flag:"):
                fl_name = arg[5:]
                subs[p.name] = _resolve_typed_var(fl_name, ("flag", "var"), "flag")
            elif allow_slot_refs and ("." in arg or "[" in arg):
                subs[p.name] = _resolve_typed_var(arg, ("flag", "var"), "flag")
            else:
                _reject_double_underscore(arg, f"`{mname}` state or flag", ln, fn)
                in_s = arg in states
                d = decl_by_domain.get(arg)
                in_f = d is not None and d.kind in ("flag", "var") and not d.is_internal
                if in_s and in_f:
                    raise _spec_err(
                        f"`{mname}`: {arg!r} is both a state and a flag; use `state:{arg}` or `flag:{arg}`", ln, fn
                    )
                if in_s:
                    subs[p.name] = f"(state == {arg})"
                elif in_f:
                    subs[p.name] = arg
                else:
                    flag_cands = {
                        k for k, v in decl_by_domain.items() if v.kind in ("flag", "var") and not v.is_internal
                    }
                    raise _spec_err(
                        f"`{mname}`: unknown state or flag {arg!r}" + _did_you_mean(arg, states | flag_cands),
                        ln,
                        fn,
                    )
        elif p.kind == "expr":
            parse_expr_fn(arg, mname)
            subs[p.name] = f"({arg})"

    def _canon_arg_tokens(val: str) -> tuple[tuple[str, str], ...]:
        toks = _tokenize_expr(val, ln, fn)
        while len(toks) >= 2 and toks[0].kind == "LPAREN" and toks[-1].kind == "RPAREN":
            depth = 0
            wraps = True
            for ti, tk in enumerate(toks):
                if tk.kind == "LPAREN":
                    depth += 1
                elif tk.kind == "RPAREN":
                    depth -= 1
                    if depth == 0 and ti < len(toks) - 1:
                        wraps = False
                        break
            if wraps and depth == 0:
                toks = toks[1:-1]
            else:
                break
        return tuple((tk.kind, str(int(tk.text)) if tk.kind == "INT" else tk.text) for tk in toks)

    raw_by_param = {p.name: a for p, a in zip(params, raw_args)}
    for p1, p2 in distinct_params:
        if _canon_arg_tokens(subs[p1]) == _canon_arg_tokens(subs[p2]):
            raise _spec_err(
                f"`{mname}` requires distinct `{p1}` and `{p2}` (got {raw_by_param[p1]!r} and {raw_by_param[p2]!r})",
                ln,
                fn,
            )
    return subs


class _ExprParser:
    """Recursive-descent parser for declarative domain boolean/integer expressions."""

    def __init__(
        self,
        expr: str,
        decl_by_domain: dict[str, VarDecl],
        *,
        allow_next: bool,
        allow_actor: bool,
        states: set[str],
        roles: set[str],
        users: set[str],
        records: set[str],
        transition_map: dict[str, TransitionMeta] | None,
        action_xry_names: set[str],
        ln: int | None,
        fn: str | None,
        where: str,
        pools: dict[str, PoolDef] | None = None,
        queues: dict[str, QueueDef] | None = None,
        bags: dict[str, BagDef] | None = None,
        bound_vars: dict[str, tuple[str, int]] | None = None,
        pools_enabled: bool = False,
        queues_enabled: bool = False,
        bags_enabled: bool = False,
        expr_macros: dict[str, ExprMacro] | None = None,
        used_expr_macros: list[str] | None = None,
        macro_stack: tuple[str, ...] = (),
        alloc_fresh_bv: Any = None,
        expr_macro_overrides: dict[str, bool] | None = None,
    ):
        self.raw = expr
        self.toks = _tokenize_expr(expr, ln, fn)
        self.pos = 0
        self.decl_by_domain = decl_by_domain
        self.allow_next = allow_next
        self.allow_actor = allow_actor
        self.states = states
        self.roles = roles
        self.users = users
        self.records = records
        self.transition_map = transition_map
        self.action_xry_names = action_xry_names
        self.ln = ln
        self.fn = fn
        self.where = where
        self.pools = pools or {}
        self.queues = queues or {}
        self.bags = bags or {}
        self.bound_vars = dict(bound_vars) if bound_vars else {}
        self.pools_enabled = pools_enabled
        self.queues_enabled = queues_enabled
        self.bags_enabled = bags_enabled
        self.expr_macros = expr_macros or {}
        self.used_expr_macros = used_expr_macros
        self.macro_stack = macro_stack
        if alloc_fresh_bv is None:
            _local_cnt = [0]
            _local_used = set(decl_by_domain) | states | roles | users | records | set(self.pools) | set(self.queues) | set(self.bags) | set(self.bound_vars) | {t.text for t in self.toks if t.kind == "IDENT"}

            def _default_alloc(prefix: str = "_mbv") -> str:
                while True:
                    cand = f"{prefix}{_local_cnt[0]}"
                    _local_cnt[0] += 1
                    if cand not in _local_used:
                        _local_used.add(cand)
                        return cand

            self.alloc_fresh_bv = _default_alloc
        else:
            self.alloc_fresh_bv = alloc_fresh_bv
        self.expr_macro_overrides = expr_macro_overrides or {}
        self.modified_xry: set[str] = set()
        self.next_containers: set[str] = set()

    def _sub_parse(
        self,
        expr_str: str,
        where_str: str,
        *,
        stack: tuple[str, ...] | None = None,
        bound_vars_override: dict[str, tuple[str, int]] | None = None,
    ) -> tuple[BoolExpr, set[str], set[str]]:
        sub = _ExprParser(
            expr_str,
            self.decl_by_domain,
            allow_next=self.allow_next,
            allow_actor=self.allow_actor,
            states=self.states,
            roles=self.roles,
            users=self.users,
            records=self.records,
            transition_map=self.transition_map,
            action_xry_names=self.action_xry_names,
            ln=self.ln,
            fn=self.fn,
            where=where_str,
            pools=self.pools,
            queues=self.queues,
            bags=self.bags,
            bound_vars=self.bound_vars if bound_vars_override is None else bound_vars_override,
            pools_enabled=self.pools_enabled,
            queues_enabled=self.queues_enabled,
            bags_enabled=self.bags_enabled,
            expr_macros=self.expr_macros,
            used_expr_macros=self.used_expr_macros,
            macro_stack=self.macro_stack if stack is None else stack,
            alloc_fresh_bv=self.alloc_fresh_bv,
            expr_macro_overrides=self.expr_macro_overrides,
        )
        ast, mods = sub.parse_full()
        return ast, mods, sub.next_containers

    def _err(self, msg: str) -> bc.XrySpecError:
        return _spec_err(f"{self.where}: {msg}", self.ln, self.fn)

    def _peek(self, off: int = 0) -> _Tok | None:
        i = self.pos + off
        return self.toks[i] if i < len(self.toks) else None

    def _pop(self) -> _Tok:
        t = self.toks[self.pos]
        self.pos += 1
        return t

    def parse_full(self) -> tuple[BoolExpr, set[str]]:
        if not self.toks:
            raise self._err("empty expression")
        ast = self._parse_iff()
        if self.pos != len(self.toks):
            raise self._err(f"unexpected trailing token {self.toks[self.pos].text!r} in {self.raw!r}")
        return ast, self.modified_xry

    def _parse_iff(self) -> BoolExpr:
        lhs = self._parse_imp()
        while (t := self._peek()) is not None and t.kind == "OP" and t.text == "<->":
            self._pop()
            rhs = self._parse_imp()
            lhs = BIff(lhs, rhs)
        return lhs

    def _parse_imp(self) -> BoolExpr:
        lhs = self._parse_or()
        if (t := self._peek()) is not None and t.kind == "OP" and t.text == "->":
            self._pop()
            rhs = self._parse_imp()
            return BImp(lhs, rhs)
        return lhs

    def _parse_or(self) -> BoolExpr:
        items = [self._parse_and()]
        while (t := self._peek()) is not None and t.kind == "IDENT" and t.text == "or":
            self._pop()
            items.append(self._parse_and())
        return items[0] if len(items) == 1 else BOr(tuple(items))

    def _parse_and(self) -> BoolExpr:
        items = [self._parse_not()]
        while (t := self._peek()) is not None and t.kind == "IDENT" and t.text == "and":
            self._pop()
            items.append(self._parse_not())
        return items[0] if len(items) == 1 else BAnd(tuple(items))

    def _parse_not(self) -> BoolExpr:
        t = self._peek()
        if t is not None and ((t.kind == "IDENT" and t.text == "not") or (t.kind == "OP" and t.text == "!")):
            self._pop()
            return BNot(self._parse_not())
        return self._parse_atom()

    def _parse_next_prefix(self) -> tuple[bool, bool]:
        t = self._peek()
        if t is not None and t.kind == "IDENT" and t.text == "next":
            nxt = self._peek(1)
            if nxt is not None and nxt.kind in ("DOT", "LPAREN"):
                if not self.allow_next:
                    kind_s = "`next.`" if nxt.kind == "DOT" else "`next(...)`"
                    raise self._err(f"{kind_s} is not allowed in {self.where}")
                self._pop()
                self._pop()
                return True, (nxt.kind == "LPAREN")
        return False, False

    def _parse_target_ref(self, is_next: bool, had_parens: bool) -> tuple[str, Any]:
        bt = self._peek()
        if bt is None or bt.kind != "IDENT":
            got = bt.text if bt else "<eof>"
            raise self._err(f"expected variable name, got {got!r}")
        base = bt.text
        if base == "next" and self._peek(1) is not None and self._peek(1).kind in ("DOT", "LPAREN"):
            raise self._err("nested `next` is not allowed")
        self._pop()
        if "__" in base:
            raise self._err(
                f"identifier {base!r} must not contain '__' (internal lowered names cannot be referenced directly)"
            )

        res: tuple[str, Any]
        if base in self.bound_vars:
            pname, slot_idx = self.bound_vars[base]
            dot = self._peek()
            if dot is None or dot.kind != "DOT":
                raise self._err(f"bound pool variable {base!r} requires `.<field>`")
            self._pop()
            ft = self._peek()
            if ft is None or ft.kind != "IDENT":
                raise self._err(f"expected field name after `{base}.`")
            self._pop()
            pool = self.pools[pname]
            if ft.text not in pool.field_map:
                raise self._err(
                    f"unknown field {ft.text!r} on pool {pname!r}" + _did_you_mean(ft.text, pool.field_map)
                )
            dom_name = f"{pname}__{slot_idx}__{ft.text}"
            res = ("decl", self.decl_by_domain[dom_name])
        elif base in self.pools:
            lb = self._peek()
            if lb is None or lb.kind != "LBRACK":
                raise self._err(f"pool {base!r} requires `[<index>].<field>`")
            self._pop()
            neg = False
            if (mt := self._peek()) is not None and mt.kind == "OP" and mt.text == "-":
                neg = True
                self._pop()
            it = self._peek()
            if it is None or it.kind != "INT":
                got = it.text if it else "<eof>"
                raise self._err(f"pool {base!r} index must be a constant integer, got {got!r}")
            self._pop()
            idx_val = -int(it.text) if neg else int(it.text)
            rb = self._peek()
            if rb is None or rb.kind != "RBRACK":
                raise self._err(f"expected ']' after pool index in `{base}[{idx_val}`")
            self._pop()
            pool = self.pools[base]
            if idx_val < 0 or idx_val >= pool.size:
                raise self._err(f"pool {base!r} index {idx_val} out of bounds 0..{pool.size - 1}")
            dot = self._peek()
            if dot is None or dot.kind != "DOT":
                raise self._err(f"expected `.<field>` after `{base}[{idx_val}]`")
            self._pop()
            ft = self._peek()
            if ft is None or ft.kind != "IDENT":
                raise self._err(f"expected field name after `{base}[{idx_val}].`")
            self._pop()
            if ft.text not in pool.field_map:
                raise self._err(
                    f"unknown field {ft.text!r} on pool {base!r}" + _did_you_mean(ft.text, pool.field_map)
                )
            dom_name = f"{base}__{idx_val}__{ft.text}"
            res = ("decl", self.decl_by_domain[dom_name])
        elif base in self.queues:
            if is_next:
                self.next_containers.add(base)
            q = self.queues[base]
            dot = self._peek()
            if dot is None or dot.kind != "DOT":
                raise self._err(f"queue {base!r} requires `.len`, `.empty`, `.full`, `.head`, or `.contains(...)`")
            self._pop()
            at = self._peek()
            if at is None or at.kind != "IDENT":
                raise self._err(f"expected attribute after `{base}.`")
            self._pop()
            attr = at.text
            if attr == "len":
                res = ("decl", self.decl_by_domain[f"{base}__len"])
            elif attr in ("empty", "full", "head"):
                res = (f"queue_{attr}", base)
            elif attr == "contains":
                lp = self._peek()
                if lp is None or lp.kind != "LPAREN":
                    raise self._err(f"`{base}.contains` requires parentheses: `{base}.contains(<item>)`")
                self._pop()
                vt = self._peek()
                if vt is None or vt.kind not in ("IDENT", "INT"):
                    raise self._err(f"expected item inside `{base}.contains(...)`")
                self._pop()
                if vt.text not in q.items:
                    raise self._err(f"unknown item {vt.text!r} for queue {base!r}" + _did_you_mean(vt.text, q.items))
                rp = self._peek()
                if rp is None or rp.kind != "RPAREN":
                    raise self._err(f"expected ')' closing `{base}.contains({vt.text})`")
                self._pop()
                res = ("queue_contains", (base, vt.text))
            else:
                raise self._err(
                    f"unknown queue attribute `{base}.{attr}`"
                    + _did_you_mean(attr, ("len", "empty", "full", "head", "contains"))
                )
        elif base in self.bags:
            if is_next:
                self.next_containers.add(base)
            b = self.bags[base]
            dot = self._peek()
            if dot is None or dot.kind != "DOT":
                raise self._err(f"bag {base!r} requires `.len`, `.empty`, `.full`, `.has(...)`, or `.count(...)`")
            self._pop()
            at = self._peek()
            if at is None or at.kind != "IDENT":
                raise self._err(f"expected attribute after `{base}.`")
            self._pop()
            attr = at.text
            if attr == "len":
                res = ("decl", self.decl_by_domain[f"{base}__len"])
            elif attr in ("empty", "full"):
                res = (f"bag_{attr}", base)
            elif attr in ("has", "count"):
                lp = self._peek()
                if lp is None or lp.kind != "LPAREN":
                    raise self._err(f"`{base}.{attr}` requires parentheses: `{base}.{attr}(<item>)`")
                self._pop()
                vt = self._peek()
                if vt is None or vt.kind not in ("IDENT", "INT"):
                    raise self._err(f"expected item inside `{base}.{attr}(...)`")
                self._pop()
                if vt.text not in b.items:
                    raise self._err(f"unknown item {vt.text!r} for bag {base!r}" + _did_you_mean(vt.text, b.items))
                rp = self._peek()
                if rp is None or rp.kind != "RPAREN":
                    raise self._err(f"expected ')' closing `{base}.{attr}({vt.text})`")
                self._pop()
                if attr == "count":
                    res = ("decl", self.decl_by_domain[f"{base}__cnt_{vt.text}"])
                else:
                    res = ("bag_has", (base, vt.text))
            else:
                raise self._err(
                    f"unknown bag attribute `{base}.{attr}`"
                    + _did_you_mean(attr, ("len", "empty", "full", "has", "count"))
                )
        else:
            if (dt := self._peek()) is not None and dt.kind == "DOT":
                nt = self._peek(1)
                suffix = f".{nt.text}" if nt is not None and nt.kind == "IDENT" else "."
                raise self._err(f"invalid dotted identifier {(base + suffix)!r}")
            decl = self.decl_by_domain.get(base)
            if decl is None or decl.is_internal:
                cands = (
                    {d.domain_name for d in self.decl_by_domain.values() if not d.is_internal}
                    | set(self.pools)
                    | set(self.queues)
                    | set(self.bags)
                    | {"true", "false"}
                )
                raise self._err(f"unknown identifier {base!r}" + _did_you_mean(base, cands))
            res = ("decl", decl)

        if had_parens:
            rp = self._peek()
            if rp is None or rp.kind != "RPAREN":
                raise self._err("expected ')' after variable inside `next(...)`")
            self._pop()
        return res

    def _parse_quantifier_body(self, kind_kw: str) -> tuple[PoolDef, list[BoolExpr]]:
        if not self.pools_enabled:
            raise self._err(f"`{kind_kw}(...)` requires `pools` feature to be enabled")
        self._pop()  # kind_kw
        lp = self._peek()
        if lp is None or lp.kind != "LPAREN":
            raise self._err(f"`{kind_kw}` requires `(<var> in <pool>: <expr>)`")
        self._pop()
        vt = self._peek()
        if vt is None or vt.kind != "IDENT":
            raise self._err(f"`{kind_kw}` expected bound variable name")
        self._pop()
        vname = vt.text
        if "__" in vname:
            raise self._err(f"`{kind_kw}` variable {vname!r} must not contain '__'")
        if vname in self.bound_vars:
            raise self._err(f"`{kind_kw}` variable {vname!r} shadows enclosing bound variable {vname!r}")
        bad_names = (
            _RESERVED_BASE
            | {"in", "forall", "exists", "count", "actor", "none", "has_role", "state"}
            | set(self.decl_by_domain)
            | set(self.pools)
            | set(self.queues)
            | set(self.bags)
            | set(self.expr_macros)
            | self.states
            | self.roles
            | self.users
            | self.records
        )
        if vname in bad_names:
            raise self._err(f"`{kind_kw}` variable {vname!r} collides with a reserved keyword or declared symbol")
        in_tok = self._peek()
        if in_tok is None or in_tok.kind != "IDENT" or in_tok.text != "in":
            raise self._err(f"`{kind_kw}` expected `in <pool>` after {vname!r}")
        self._pop()
        pt = self._peek()
        if pt is None or pt.kind != "IDENT" or pt.text not in self.pools:
            got = pt.text if pt else "<eof>"
            raise self._err(f"`{kind_kw}`: unknown pool {got!r}" + _did_you_mean(got, self.pools))
        self._pop()
        pool = self.pools[pt.text]
        col = self._peek()
        if col is None or col.kind != "COLON":
            raise self._err(f"`{kind_kw}` expected `:` before body expression")
        self._pop()

        body_start = self.pos
        results: list[BoolExpr] = []
        body_end: int | None = None
        try:
            for idx in range(pool.size):
                self.pos = body_start
                self.bound_vars[vname] = (pool.name, idx)
                item = self._parse_iff()
                if body_end is None:
                    body_end = self.pos
                results.append(item)
        finally:
            self.bound_vars.pop(vname, None)

        assert body_end is not None
        self.pos = body_end
        rp = self._peek()
        if rp is None or rp.kind != "RPAREN":
            raise self._err(f"missing ')' closing `{kind_kw}({vname} in {pool.name}: ...)`")
        self._pop()
        return pool, results

    def _parse_int_const(self, ctx: str) -> int:
        neg = False
        if (t := self._peek()) is not None and t.kind == "OP" and t.text == "-":
            neg = True
            self._pop()
        nt = self._peek()
        if nt is None or nt.kind != "INT":
            got = nt.text if nt else "<eof>"
            raise self._err(f"expected integer constant {ctx}, got {got!r}")
        self._pop()
        return -int(nt.text) if neg else int(nt.text)

    def _try_parse_int_const_before_count(self) -> BoolExpr | None:
        if not self.pools_enabled:
            return None
        saved = self.pos
        neg = False
        t = self._peek()
        if t is not None and t.kind == "OP" and t.text == "-":
            neg = True
            self._pop()
            t = self._peek()
        if t is None or t.kind != "INT":
            self.pos = saved
            return None
        val = -int(t.text) if neg else int(t.text)
        self._pop()
        op_t = self._peek()
        cnt_t = self._peek(1)
        lp_t = self._peek(2)
        if (
            op_t is not None
            and op_t.kind == "OP"
            and op_t.text in ("==", "!=", "<", "<=", ">", ">=")
            and cnt_t is not None
            and cnt_t.kind == "IDENT"
            and cnt_t.text == "count"
            and lp_t is not None
            and lp_t.kind == "LPAREN"
        ):
            self._pop()  # op_t
            _pool, conds = self._parse_quantifier_body("count")
            return _desugar_count(conds, _FLIP_CMP[op_t.text], val, self._err)
        self.pos = saved
        return None

    def _make_int_cmp(self, op: str, lhs: IntExpr, rhs: IntExpr) -> IntCmp:
        if isinstance(lhs, IVar) and isinstance(rhs, IConst):
            vals = self.decl_by_domain[lhs.name].values
            if rhs.value < vals[0] or rhs.value > vals[-1]:
                raise _RangeError(
                    f"{self._format_loc_prefix()}{self.where}: integer literal {rhs.value} is outside `{lhs.name}` bounds {vals[0]}..{vals[-1]}"
                )
        elif isinstance(rhs, IVar) and isinstance(lhs, IConst):
            vals = self.decl_by_domain[rhs.name].values
            if lhs.value < vals[0] or lhs.value > vals[-1]:
                raise _RangeError(
                    f"{self._format_loc_prefix()}{self.where}: integer literal {lhs.value} is outside `{rhs.name}` bounds {vals[0]}..{vals[-1]}"
                )
        return IntCmp(op, lhs, rhs)

    def _format_loc_prefix(self) -> str:
        if self.ln is not None:
            return f"{self.fn}:{self.ln}: " if self.fn else f"line {self.ln}: "
        return f"{self.fn}: " if self.fn else ""

    def _queue_head_expr(self, qname: str, item: str, positive: bool, is_next: bool) -> BoolExpr:
        head_eq = BAnd(
            (
                IntCmp(">", IVar(f"{qname}__len", is_next=is_next), IConst(0)),
                EnumEq(f"{qname}__slot_0", item, positive=True, is_next=is_next),
            )
        )
        return head_eq if positive else BNot(head_eq)

    def _parse_atom(self) -> BoolExpr:
        t = self._peek()
        if t is None:
            raise self._err(f"unexpected end of expression in {self.raw!r}")
        if t.kind == "LPAREN":
            saved_pos = self.pos
            saved_mod = set(self.modified_xry)
            saved_nc = set(self.next_containers)
            try:
                lhs_int = self._parse_int_expr()
                cmp_tok = self._peek()
                if cmp_tok is not None and cmp_tok.kind == "OP" and cmp_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    self._pop()
                    rhs_int = self._parse_int_expr()
                    return self._make_int_cmp(cmp_tok.text, lhs_int, rhs_int)
            except (bc.XryLimitError, _RangeError):
                raise
            except bc.XrySpecError:
                pass
            self.pos = saved_pos
            self.modified_xry = saved_mod
            self.next_containers = saved_nc
            self._pop()
            inner = self._parse_iff()
            closing = self._peek()
            if closing is None or closing.kind != "RPAREN":
                raise self._err(f"missing ')' in {self.raw!r}")
            self._pop()
            return inner

        cnt_rhs = self._try_parse_int_const_before_count()
        if cnt_rhs is not None:
            return cnt_rhs

        if t.kind == "IDENT" and t.text == "true":
            self._pop()
            return BConst(True)
        if t.kind == "IDENT" and t.text == "false":
            self._pop()
            return BConst(False)
        if t.kind == "IDENT" and t.text == "unchanged":
            self._pop()
            if not self.allow_next:
                raise self._err(f"`unchanged(...)` is not allowed in {self.where}")
            if self._peek() is None or self._peek().kind != "LPAREN":
                raise self._err("`unchanged` requires parentheses: `unchanged(v1, v2, ...)`")
            self._pop()
            names: list[str] = []
            while True:
                nt = self._peek()
                if nt is None or nt.kind != "IDENT":
                    raise self._err("expected variable name inside `unchanged(...)`")
                if nt.text in self.pools:
                    self._pop()
                    if self._peek() is not None and self._peek().kind == "LBRACK":
                        self.pos -= 1
                        kind, val = self._parse_target_ref(False, False)
                        assert kind == "decl"
                        self.modified_xry.add(val.xry_name)
                        names.append(val.domain_name)
                    else:
                        pool = self.pools[nt.text]
                        for idx in range(pool.size):
                            for pf in pool.fields:
                                dn = f"{pool.name}__{idx}__{pf.name}"
                                self.modified_xry.add(self.decl_by_domain[dn].xry_name)
                                names.append(dn)
                elif nt.text in self.queues and (self._peek(1) is None or self._peek(1).kind in ("COMMA", "RPAREN")):
                    self._pop()
                    q = self.queues[nt.text]
                    self.next_containers.add(q.name)
                    dn_len = f"{q.name}__len"
                    self.modified_xry.add(self.decl_by_domain[dn_len].xry_name)
                    names.append(dn_len)
                    for k in range(q.cap):
                        dn_s = f"{q.name}__slot_{k}"
                        self.modified_xry.add(self.decl_by_domain[dn_s].xry_name)
                        names.append(dn_s)
                elif nt.text in self.bags and (self._peek(1) is None or self._peek(1).kind in ("COMMA", "RPAREN")):
                    self._pop()
                    b = self.bags[nt.text]
                    self.next_containers.add(b.name)
                    dn_len = f"{b.name}__len"
                    self.modified_xry.add(self.decl_by_domain[dn_len].xry_name)
                    names.append(dn_len)
                    for item in b.items:
                        dn_c = f"{b.name}__cnt_{item}"
                        self.modified_xry.add(self.decl_by_domain[dn_c].xry_name)
                        names.append(dn_c)
                else:
                    kind, val = self._parse_target_ref(False, False)
                    if kind != "decl":
                        raise self._err("expected variable inside `unchanged(...)`")
                    if val.is_container_internal:
                        self.next_containers.add(val.domain_name.split("__", 1)[0])
                    self.modified_xry.add(val.xry_name)
                    names.append(val.domain_name)
                sep = self._peek()
                if sep is not None and sep.kind == "COMMA":
                    self._pop()
                    continue
                if sep is not None and sep.kind == "RPAREN":
                    self._pop()
                    break
                raise self._err("expected ',' or ')' inside `unchanged(...)`")
            return UnchangedExpr(tuple(names))

        # Check `actor ==/!= <slot>` (valid in transition `when`)
        if t.kind == "IDENT" and t.text == "actor":
            if not self.allow_actor:
                raise self._err("`actor` can only be used inside a transition `when` guard")
            self._pop()
            op_tok = self._peek()
            if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                raise self._err("`actor` must be followed by `== <slot>` or `!= <slot>`")
            self._pop()
            rhs_tok = self._peek()
            if rhs_tok is None or rhs_tok.kind != "IDENT" or rhs_tok.text not in self.records:
                got = rhs_tok.text if rhs_tok else "<eof>"
                raise self._err(f"expected record slot after `actor {op_tok.text}`, got {got!r}" + _did_you_mean(got, self.records))
            self._pop()
            return ActorEqSlot(rhs_tok.text, positive=(op_tok.text == "=="))

        # Quantifiers & cardinality aggregates (when `pools` enabled)
        if t.kind == "IDENT" and t.text in ("forall", "exists") and self.pools_enabled:
            kw = t.text
            _pool, conds = self._parse_quantifier_body(kw)
            if kw == "forall":
                return conds[0] if len(conds) == 1 else BAnd(tuple(conds))
            return conds[0] if len(conds) == 1 else BOr(tuple(conds))

        if t.kind == "IDENT" and t.text == "count" and self._peek(1) is not None and self._peek(1).kind == "LPAREN":
            _pool, conds = self._parse_quantifier_body("count")
            op_tok = self._peek()
            if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!=", "<", "<=", ">", ">="):
                raise self._err("`count(...)` must be compared with ==, !=, <, <=, >, or >=")
            self._pop()
            k = self._parse_int_const("on RHS of `count(...)` comparison")
            return _desugar_count(conds, op_tok.text, k, self._err)

        # `<item> ==/!= [next.]<queue>.head`
        if (
            self.queues_enabled
            and t.kind in ("IDENT", "INT")
            and t.text not in self.bound_vars
            and (op_t := self._peek(1)) is not None
            and op_t.kind == "OP"
            and op_t.text in ("==", "!=")
        ):
            saved_pos = self.pos
            saved_mod = set(self.modified_xry)
            saved_nc = set(self.next_containers)
            self._pop()  # item
            self._pop()  # op
            try:
                rhs_next, rhs_parens = self._parse_next_prefix()
                rhs_t = self._peek()
                if rhs_t is not None and rhs_t.kind == "IDENT" and rhs_t.text in self.queues:
                    rkind, rval = self._parse_target_ref(rhs_next, rhs_parens)
                    if rkind == "queue_head":
                        q = self.queues[rval]
                        if t.text not in q.items:
                            raise self._err(
                                f"unknown item {t.text!r} for queue {rval!r}" + _did_you_mean(t.text, q.items)
                            )
                        return self._queue_head_expr(rval, t.text, op_t.text == "==", rhs_next)
            except bc.XrySpecError as e:
                if "unknown item" in str(e) or "is not allowed" in str(e):
                    raise
            self.pos = saved_pos
            self.modified_xry = saved_mod
            self.next_containers = saved_nc

        # Bound pool variable compile-time slot equality/inequality: `<v1> ==/!= <v2>`
        if t.kind == "IDENT" and t.text in self.bound_vars and (self._peek(1) is None or self._peek(1).kind != "DOT"):
            self._pop()
            op_tok = self._peek()
            if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                raise self._err(f"bound pool variable {t.text!r} requires `.<field>` or `==`/`!=` with another bound variable")
            self._pop()
            rhs_tok = self._peek()
            if rhs_tok is None or rhs_tok.kind != "IDENT" or rhs_tok.text not in self.bound_vars:
                got = rhs_tok.text if rhs_tok else "<eof>"
                raise self._err(f"expected bound pool variable after `{t.text} {op_tok.text}`, got {got!r}")
            self._pop()
            p1, idx1 = self.bound_vars[t.text]
            p2, idx2 = self.bound_vars[rhs_tok.text]
            if p1 != p2:
                raise self._err(
                    f"cannot compare bound variables {t.text!r} (pool {p1!r}) and {rhs_tok.text!r} (pool {p2!r}) from different pools"
                )
            return BConst((idx1 == idx2) if op_tok.text == "==" else (idx1 != idx2))

        # Distinguish boolean/enum/record/container atom vs integer comparison.
        if t.kind == "IDENT":
            if t.text in self.expr_macros:
                mname = t.text
                macro = self.expr_macros[mname]
                if mname in self.macro_stack:
                    chain = " -> ".join([*self.macro_stack, mname])
                    raise self._err(f"cyclic expression macro call: {chain}")
                self._pop()
                nxt = self._peek()
                if nxt is not None and nxt.kind == "DOT":
                    nt = self._peek(1)
                    suffix = f".{nt.text}" if nt is not None and nt.kind == "IDENT" else "."
                    raise self._err(f"expression macro {mname!r} does not support `{suffix}`")
                if nxt is not None and nxt.kind == "LBRACK":
                    raise self._err(f"expression macro {mname!r} cannot be indexed with `[...]`")
                raw_args: list[str] = []
                if nxt is not None and nxt.kind == "LPAREN":
                    self._pop()
                    if (rp := self._peek()) is not None and rp.kind == "RPAREN":
                        self._pop()
                    else:
                        arg_start_tok = self._peek()
                        if arg_start_tok is None:
                            raise self._err(f"unclosed '(' in call to `{mname}(...)`")
                        depth = 1
                        brack_depth = 0
                        last_tok: _Tok | None = None
                        while True:
                            cur = self._peek()
                            if cur is None:
                                raise self._err(f"unclosed '(' in call to `{mname}(...)`")
                            if cur.kind == "LPAREN":
                                depth += 1
                                last_tok = self._pop()
                            elif cur.kind == "LBRACK":
                                brack_depth += 1
                                last_tok = self._pop()
                            elif cur.kind == "RBRACK":
                                if brack_depth == 0:
                                    raise self._err(f"unexpected ']' in call to `{mname}(...)`")
                                brack_depth -= 1
                                last_tok = self._pop()
                            elif cur.kind == "RPAREN":
                                if depth == 1:
                                    if brack_depth != 0:
                                        raise self._err(f"unclosed '[' in call to `{mname}(...)`")
                                    if last_tok is None:
                                        raise self._err(f"empty argument in call to `{mname}(...)`")
                                    raw_args.append(self.raw[arg_start_tok.start : last_tok.end].strip())
                                    self._pop()
                                    break
                                depth -= 1
                                last_tok = self._pop()
                            elif cur.kind == "COMMA" and depth == 1 and brack_depth == 0:
                                if last_tok is None:
                                    raise self._err(f"empty argument before ',' in call to `{mname}(...)`")
                                raw_args.append(self.raw[arg_start_tok.start : last_tok.end].strip())
                                self._pop()
                                arg_start_tok = self._peek()
                                last_tok = None
                                if arg_start_tok is None:
                                    raise self._err(f"unclosed '(' in call to `{mname}(...)`")
                            else:
                                last_tok = self._pop()

                subs = _validate_macro_args(
                    mname,
                    macro.params,
                    macro.distinct_params,
                    raw_args,
                    decl_by_domain=self.decl_by_domain,
                    states=self.states,
                    roles=self.roles,
                    users=self.users,
                    records=self.records,
                    pools=self.pools,
                    queues=self.queues,
                    bags=self.bags,
                    bound_vars=self.bound_vars,
                    parse_expr_fn=lambda e_s, w_s: self._sub_parse(e_s, w_s),
                    allow_slot_refs=True,
                    ln=self.ln,
                    fn=self.fn,
                )
                if self.used_expr_macros is not None and mname not in self.used_expr_macros:
                    self.used_expr_macros.append(mname)
                cmp_nxt = self._peek()
                if cmp_nxt is not None and cmp_nxt.kind == "OP" and cmp_nxt.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean expression macro `{mname}` cannot be compared with `{cmp_nxt.text}`")
                if mname in self.expr_macro_overrides:
                    return BConst(self.expr_macro_overrides[mname])

                callee_bvs: dict[str, tuple[str, int]] = {}
                if self.bound_vars and subs:
                    non_bv_lhs = {"state", "actor"} | set(self.decl_by_domain) | self.records
                    bv_rename = {bv: self.alloc_fresh_bv("_cbv") for bv in self.bound_vars}
                    for bv, cbv in bv_rename.items():
                        callee_bvs[cbv] = self.bound_vars[bv]
                    subs = {
                        pk: _rename_caller_bound_vars_in_arg(pv, bv_rename, non_bv_lhs, self.ln, self.fn)
                        for pk, pv in subs.items()
                    }
                alpha_tmpl = _alpha_rename_template(macro.expr, self.alloc_fresh_bv)
                expanded = re.sub(r"\{([^{}]+)\}", lambda m: subs[m.group(1)], alpha_tmpl)
                sub_ast, sub_mods, sub_nc = self._sub_parse(
                    expanded,
                    f"{self.where} ({mname})",
                    stack=(*self.macro_stack, mname),
                    bound_vars_override=callee_bvs,
                )
                self.modified_xry.update(sub_mods)
                self.next_containers.update(sub_nc)
                return sub_ast

            saved_pos = self.pos
            saved_mod = set(self.modified_xry)
            saved_nc = set(self.next_containers)
            is_next, had_parens = self._parse_next_prefix()
            ref_kind, ref_val = self._parse_target_ref(is_next, had_parens)

            if ref_kind == "queue_empty":
                q = self.queues[ref_val]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{q.name}.empty` cannot be compared with `{nxt_tok.text}`")
                return IntCmp("==", IVar(f"{q.name}__len", is_next=is_next), IConst(0))

            if ref_kind == "queue_full":
                q = self.queues[ref_val]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{q.name}.full` cannot be compared with `{nxt_tok.text}`")
                return IntCmp("==", IVar(f"{q.name}__len", is_next=is_next), IConst(q.cap))

            if ref_kind == "queue_head":
                q = self.queues[ref_val]
                op_tok = self._peek()
                if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                    raise self._err(f"`{q.name}.head` requires `== <item>` or `!= <item>`")
                self._pop()
                vt = self._peek()
                if vt is None or vt.kind not in ("IDENT", "INT"):
                    raise self._err(f"expected item after `{q.name}.head {op_tok.text}`")
                self._pop()
                if vt.text not in q.items:
                    raise self._err(f"unknown item {vt.text!r} for queue {q.name!r}" + _did_you_mean(vt.text, q.items))
                return self._queue_head_expr(q.name, vt.text, op_tok.text == "==", is_next)

            if ref_kind == "queue_contains":
                qname, item = ref_val
                q = self.queues[qname]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{qname}.contains(...)` cannot be compared with `{nxt_tok.text}`")
                terms = tuple(
                    BAnd(
                        (
                            EnumEq(f"{qname}__slot_{k}", item, positive=True, is_next=is_next),
                            IntCmp(">", IVar(f"{qname}__len", is_next=is_next), IConst(k)),
                        )
                    )
                    for k in range(q.cap)
                )
                return terms[0] if len(terms) == 1 else BOr(terms)

            if ref_kind == "bag_empty":
                b = self.bags[ref_val]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{b.name}.empty` cannot be compared with `{nxt_tok.text}`")
                return IntCmp("==", IVar(f"{b.name}__len", is_next=is_next), IConst(0))

            if ref_kind == "bag_full":
                b = self.bags[ref_val]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{b.name}.full` cannot be compared with `{nxt_tok.text}`")
                return IntCmp("==", IVar(f"{b.name}__len", is_next=is_next), IConst(b.cap))

            if ref_kind == "bag_has":
                bname, item = ref_val
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{bname}.has(...)` cannot be compared with `{nxt_tok.text}`")
                return IntCmp(">", IVar(f"{bname}__cnt_{item}", is_next=is_next), IConst(0))

            assert ref_kind == "decl"
            decl: VarDecl = ref_val
            vname = decl.domain_name
            if decl.kind in ("flag", "var"):
                if is_next:
                    self.modified_xry.add(decl.xry_name)
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{vname}` cannot be compared with `{nxt_tok.text}`")
                return BoolRef(vname, positive=True, is_next=is_next)

            if decl.kind in ("state", "enum"):
                op_tok = self._peek()
                if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                    raise self._err(f"`{vname}` requires `== <value>` or `!= <value>`")
                self._pop()
                vt = self._peek()
                if vt is None or vt.kind not in ("IDENT", "INT"):
                    raise self._err(f"expected value after `{vname} {op_tok.text}`")
                self._pop()
                if vt.text not in decl.values:
                    raise self._err(
                        f"unknown value {vt.text!r} for `{vname}`" + _did_you_mean(vt.text, decl.values)
                    )
                if is_next:
                    self.modified_xry.add(decl.xry_name)
                pos = op_tok.text == "=="
                if decl.kind == "state":
                    return StateEq(vt.text, positive=pos, is_next=is_next)
                return EnumEq(vname, vt.text, positive=pos, is_next=is_next)

            if decl.kind == "record":
                op_tok = self._peek()
                if op_tok is not None and op_tok.kind == "IDENT" and op_tok.text == "has_role":
                    self._pop()
                    rt = self._peek()
                    if rt is None or rt.kind != "IDENT" or rt.text not in self.roles:
                        got = rt.text if rt else "<eof>"
                        raise self._err(f"unknown role {got!r} in `{vname} has_role`" + _did_you_mean(got, self.roles))
                    self._pop()
                    if is_next:
                        self.modified_xry.add(decl.xry_name)
                    return RecHasRole(vname, rt.text, positive=True, is_next=is_next)
                if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                    raise self._err(f"record slot `{vname}` expects `==`, `!=`, or `has_role`")
                self._pop()
                is_next2, had_parens2 = self._parse_next_prefix()
                rhs_tok = self._peek()
                if rhs_tok is None or rhs_tok.kind != "IDENT":
                    raise self._err(f"expected `none`, a user, or a record slot after `{vname} {op_tok.text}`")
                self._pop()
                rname = rhs_tok.text
                if had_parens2:
                    rp2 = self._peek()
                    if rp2 is None or rp2.kind != "RPAREN":
                        raise self._err("expected ')' after variable inside `next(...)`")
                    self._pop()
                if is_next or is_next2:
                    if is_next:
                        self.modified_xry.add(decl.xry_name)
                    if is_next2:
                        rdecl = self.decl_by_domain.get(rname)
                        if rdecl is not None:
                            self.modified_xry.add(rdecl.xry_name)
                pos = op_tok.text == "=="
                if rname == "none" and not is_next2:
                    return RecEqUser(vname, "none", positive=pos, is_next=is_next)
                if rname in self.users and not is_next2:
                    return RecEqUser(vname, rname, positive=pos, is_next=is_next)
                if rname in self.records:
                    return RecEqRec(vname, rname, positive=pos, is_next1=is_next, is_next2=is_next2)
                raise self._err(
                    f"unknown record operand {rname!r} (expected `none`, a user, or a record slot)"
                    + _did_you_mean(rname, self.users | self.records | {"none"})
                )

            assert decl.kind in ("counter", "int")
            self.pos = saved_pos
            self.modified_xry = saved_mod
            self.next_containers = saved_nc

        # Integer comparison: <int_expr> <cmp_op> <int_expr>
        lhs = self._parse_int_expr()
        cmp_tok = self._peek()
        if cmp_tok is None or cmp_tok.kind != "OP" or cmp_tok.text not in ("==", "!=", "<", "<=", ">", ">="):
            raise self._err(f"integer expression must be compared with ==, !=, <, <=, >, or >= in {self.raw!r}")
        self._pop()
        rhs = self._parse_int_expr()

        return self._make_int_cmp(cmp_tok.text, lhs, rhs)

    def _parse_int_expr(self) -> IntExpr:
        lhs = self._parse_int_term()
        while (t := self._peek()) is not None and t.kind == "OP" and t.text in ("+", "-"):
            self._pop()
            rhs = self._parse_int_term()
            lhs = IBin(t.text, lhs, rhs)
        return lhs

    def _parse_int_term(self) -> IntExpr:
        t = self._peek()
        if t is None:
            raise self._err(f"expected integer term in {self.raw!r}")
        if t.kind == "OP" and t.text == "-":
            self._pop()
            sub = self._parse_int_term()
            if isinstance(sub, IConst):
                return IConst(-sub.value)
            return INeg(sub)
        if t.kind == "INT":
            self._pop()
            return IConst(int(t.text))
        if t.kind == "LPAREN":
            self._pop()
            sub = self._parse_int_expr()
            closing = self._peek()
            if closing is None or closing.kind != "RPAREN":
                raise self._err(f"missing ')' in integer expression {self.raw!r}")
            self._pop()
            return sub
        if t.kind == "IDENT":
            is_next, had_parens = self._parse_next_prefix()
            ref_kind, ref_val = self._parse_target_ref(is_next, had_parens)
            if ref_kind != "decl" or ref_val.kind not in ("counter", "int"):
                desc = ref_val.domain_name if ref_kind == "decl" else str(ref_val)
                raise self._err(
                    f"{desc!r} is not an integer/counter variable"
                    + _did_you_mean(desc, [k for k, d in self.decl_by_domain.items() if d.kind in ("counter", "int")])
                )
            if is_next and not ref_val.is_container_internal:
                self.modified_xry.add(ref_val.xry_name)
            return IVar(ref_val.domain_name, is_next=is_next)
        raise self._err(f"expected integer term, got {t.text!r}")


# ------------------------------------------------------------------ Directive & Spec Parsing
def _parse_ident_list(text: str, what: str, ln: int | None, fn: str | None) -> list[str]:
    parts = [p.strip() for p in text.replace(",", " ").split() if p.strip()]
    if not parts:
        raise _spec_err(f"`{what}` expects at least one identifier", ln, fn)
    for p in parts:
        if not _IDENT_RE.fullmatch(p):
            raise _spec_err(f"invalid identifier {p!r} in `{what}`", ln, fn)
    return parts


def _split_target_refs(text: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in text:
        if ch == "[":
            depth += 1
            cur.append(ch)
        elif ch == "]" and depth > 0:
            depth -= 1
            cur.append(ch)
        elif depth == 0 and (ch.isspace() or ch == ","):
            if cur:
                items.append("".join(cur))
                cur.clear()
        else:
            cur.append(ch)
    if cur:
        items.append("".join(cur))
    return items


def _split_top_level_arrow(text: str) -> tuple[str, str] | None:
    depth = 0
    hits: list[int] = []
    i = 0
    while i < len(text) - 1:
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and text[i : i + 2] == "->":
            # Distinguish `<->` vs `->`
            if i > 0 and text[i - 1] == "<":
                i += 2
                continue
            hits.append(i)
            i += 2
            continue
        i += 1
    if len(hits) != 1:
        return None
    idx = hits[0]
    return text[:idx].strip(), text[idx + 2 :].strip()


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


def _strip_optional_when(body: str) -> tuple[str, str]:
    """Split optional trailing `when <expr>` at parenthesis depth 0."""
    m = None
    depth = 0
    for idx in range(len(body)):
        if body[idx] == "(":
            depth += 1
        elif body[idx] == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and body[idx : idx + 4] == "when":
            prev_ok = idx > 0 and body[idx - 1].isspace()
            next_ok = idx + 4 < len(body) and body[idx + 4].isspace()
            if prev_ok and next_ok:
                m = idx
                break
    if m is None:
        return body.strip(), "true"
    return body[:m].strip(), body[m + 4 :].strip()


def _substitute_actor_in_expr(expr: BoolExpr, user: str) -> BoolExpr:
    if isinstance(expr, ActorEqSlot):
        return RecEqUser(expr.slot, user, positive=expr.positive)
    if isinstance(expr, BNot):
        return BNot(_substitute_actor_in_expr(expr.sub, user))
    if isinstance(expr, BAnd):
        return BAnd(tuple(_substitute_actor_in_expr(x, user) for x in expr.items))
    if isinstance(expr, BOr):
        return BOr(tuple(_substitute_actor_in_expr(x, user) for x in expr.items))
    if isinstance(expr, BImp):
        return BImp(_substitute_actor_in_expr(expr.lhs, user), _substitute_actor_in_expr(expr.rhs, user))
    if isinstance(expr, BIff):
        return BIff(_substitute_actor_in_expr(expr.lhs, user), _substitute_actor_in_expr(expr.rhs, user))
    return expr


def parse_declarative_spec(
    schema: DeclarativeSchema,
    text: str,
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    disabled_macros: frozenset[str] = frozenset(),
    expr_macro_overrides: dict[str, bool] | None = None,
    disabled_effect_macros: frozenset[str] = frozenset(),
) -> DeclarativeSpec:
    resolved = _resolve_includes(
        text,
        schema.keywords["include"],
        bool(schema.features["includes"]),
        base_dir,
        source_name,
    )

    mode = schema.default_mode
    seen_mode = False
    steps = schema.default_steps
    seen_steps = False
    steps_loc: tuple[int | None, str | None] = (None, None)

    states: list[str] = []
    seen_states_dir = False
    initial_state: str | None = None
    seen_initial_dir = False
    roles: list[str] = []
    seen_roles_dir = False
    users: dict[str, tuple[str, ...]] = {}
    records: list[str] = []
    seen_records_dir = False

    flags: list[str] = []
    vars_bool: list[str] = []
    counters: list[tuple[str, int, int]] = []  # (name, lo, hi), init=0
    ints: list[tuple[str, int, int]] = []
    enums: list[tuple[str, tuple[str, ...]]] = []

    pools: dict[str, PoolDef] = {}
    queues: dict[str, QueueDef] = {}
    bags: dict[str, BagDef] = {}

    raw_items: dict[str, list[tuple[int, str | None, str]]] = {
        k: []
        for k in (
            "init",
            "deny",
            "transition",
            "action",
            "trans",
            "forbid",
            "eventually",
            "always_eventually",
            "fair",
            "weak_fair",
            "strong_fair",
        )
    }
    assume_items: list[tuple[int, str | None, str, str]] = []
    macro_calls: list[tuple[int, str | None, str, str]] = []

    all_active_surfaces = set(schema.surface_to_canonical) | set(schema.properties)

    def _parse_pool_field(seg: str, pname: str, fln: int | None, ffn: str | None) -> PoolFieldDef:
        if ":" not in seg:
            raise _spec_err(f"pool {pname!r} field {seg!r} must have `<name>: <type>`", fln, ffn)
        fname_raw, ftype_raw = seg.split(":", 1)
        fname = fname_raw.strip()
        if not _IDENT_RE.fullmatch(fname):
            raise _spec_err(f"invalid field name {fname!r} in pool {pname!r}", fln, ffn)
        _reject_double_underscore(fname, f"pool {pname!r} field", fln, ffn)
        type_part = ftype_raw
        def_part: str | None = None
        if "=" in ftype_raw:
            type_part, def_raw = ftype_raw.split("=", 1)
            def_part = def_raw.strip()
            if not def_part:
                raise _spec_err(f"pool {pname!r} field {fname!r}: missing default value after '='", fln, ffn)
        type_part = type_part.strip()
        if type_part == "bool":
            if def_part is not None and def_part not in ("true", "false"):
                raise _spec_err(
                    f"pool {pname!r} field {fname!r}: bool default must be 'true' or 'false', got {def_part!r}",
                    fln,
                    ffn,
                )
            return PoolFieldDef(fname, "bool", (), (def_part == "true") if def_part is not None else None)
        m_enum = re.fullmatch(r"enum\s*\(([^()]*)\)", type_part)
        if m_enum:
            vals = [v.strip() for v in m_enum.group(1).split(",") if v.strip()] if m_enum.group(1).strip() else []
            if not vals or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in vals):
                raise _spec_err(f"pool {pname!r} field {fname!r}: invalid enum values in {type_part!r}", fln, ffn)
            for v in vals:
                _reject_double_underscore(v, f"pool {pname!r} field {fname!r} enum value", fln, ffn)
            if len(set(vals)) != len(vals):
                raise _spec_err(f"pool {pname!r} field {fname!r}: duplicate enum value", fln, ffn)
            if len(vals) > schema.limits["max_enum_values"] or len(vals) > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"pool {pname!r} field {fname!r} has {len(vals)} enum values (> max_enum_values={schema.limits['max_enum_values']})",
                    fln,
                    ffn,
                )
            if def_part is not None and def_part not in vals:
                raise _spec_err(
                    f"pool {pname!r} field {fname!r}: unknown enum default {def_part!r}" + _did_you_mean(def_part, vals),
                    fln,
                    ffn,
                )
            return PoolFieldDef(fname, "enum", tuple(vals), def_part)
        m_int = re.fullmatch(r"int\s+(-?\d+)\.\.(-?\d+)", type_part)
        if m_int:
            lo, hi = int(m_int.group(1)), int(m_int.group(2))
            if lo > hi:
                raise _spec_err(f"pool {pname!r} field {fname!r}: int bounds {lo}..{hi} have lo > hi", fln, ffn)
            width = hi - lo + 1
            if width > schema.limits["max_int_width"] or width > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"pool {pname!r} field {fname!r} int width ({width}) exceeds limit ({schema.limits['max_int_width']})",
                    fln,
                    ffn,
                )
            def_int: int | None = None
            if def_part is not None:
                if not re.fullmatch(r"-?\d+", def_part):
                    raise _spec_err(
                        f"pool {pname!r} field {fname!r}: int default must be an integer, got {def_part!r}", fln, ffn
                    )
                def_int = int(def_part)
                if def_int < lo or def_int > hi:
                    raise _spec_err(
                        f"pool {pname!r} field {fname!r}: default {def_int} is outside bounds {lo}..{hi}", fln, ffn
                    )
            return PoolFieldDef(fname, "int", (lo, hi), def_int)
        raise _spec_err(
            f"pool {pname!r} field {fname!r}: expected `bool`, `enum(v1, ...)`, or `int lo..hi`, got {type_part!r}",
            fln,
            ffn,
        )

    def _split_pool_segments(chunk: str, fln: int | None, ffn: str | None) -> list[str]:
        segs: list[str] = []
        cur: list[str] = []
        depth = 0
        for ch in chunk:
            if ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                if depth == 0:
                    raise _spec_err("unexpected ')' in `pool` field declaration", fln, ffn)
                depth -= 1
                cur.append(ch)
            elif depth == 0 and ch in (";", ","):
                s = "".join(cur).strip()
                if s:
                    segs.append(s)
                cur.clear()
            else:
                cur.append(ch)
        if depth != 0:
            raise _spec_err("unclosed '(' in `pool` field declaration", fln, ffn)
        s = "".join(cur).strip()
        if s:
            segs.append(s)
        return segs

    line_idx = 0
    while line_idx < len(resolved):
        sl = resolved[line_idx]
        line_idx += 1
        ln, fn = sl.line_no, sl.file
        line = _strip_line_comment(sl.text).strip()
        if not line:
            continue
        parts = line.split(None, 1)
        head = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        canon = schema.surface_to_canonical.get(head)
        if canon is None:
            if head in schema.properties:
                macro_def = schema.properties[head]
                if not rest and macro_def.params:
                    raise _spec_err(f"`{head}` requires arguments", ln, fn)
                macro_calls.append((ln, fn, head, rest))
                continue
            if head in schema.expr_macros:
                raise _spec_err(
                    f"expression macro {head!r} cannot be used as a top-level directive; use it inside an expression",
                    ln,
                    fn,
                )
            if head in schema.effect_macros:
                apply_kw_surf = schema.keywords.get("apply", "apply")
                raise _spec_err(
                    f"effect macro {head!r} cannot be used as a top-level directive; use `{apply_kw_surf} {head}` inside a transition/action",
                    ln,
                    fn,
                )
            # Friendly error when using a known keyword disabled by features.
            disabled_match = [c for c, surf in schema.keywords.items() if surf == head]
            if disabled_match:
                raise _spec_err(f"`{head}` is not enabled in domain `{schema.name}`", ln, fn)
            raise _spec_err(f"unknown directive {head!r}" + _did_you_mean(head, all_active_surfaces), ln, fn)

        if canon == "mode":
            if seen_mode:
                raise _spec_err(f"duplicate `{head}` directive", ln, fn)
            seen_mode = True
            if rest not in bc.MODES:
                raise _spec_err(f"unknown mode {rest!r} (expected one of: {', '.join(bc.MODES)})", ln, fn)
            if rest not in schema.allowed_modes:
                raise _spec_err(
                    f"mode {rest!r} is not allowed in domain `{schema.name}` "
                    f"(allowed: {', '.join(schema.allowed_modes)})",
                    ln,
                    fn,
                )
            mode = rest
        elif canon == "steps":
            if seen_steps:
                raise _spec_err(f"duplicate `{head}` directive", ln, fn)
            seen_steps = True
            steps_loc = (ln, fn)
            if not (rest.isascii() and rest.isdigit()):
                raise _spec_err(f"`{head}` needs a non-negative integer, got {rest!r}", ln, fn)
            steps = int(rest)
            if steps > schema.limits["max_steps"]:
                raise _spec_err(
                    f"`{head}` ({steps}) exceeds domain limit max_steps={schema.limits['max_steps']}", ln, fn
                )
        elif canon == "states":
            if seen_states_dir:
                raise _spec_err(f"duplicate `{head}` declaration", ln, fn)
            seen_states_dir = True
            slist = _parse_ident_list(rest, head, ln, fn)
            for s in slist:
                _reject_double_underscore(s, "state", ln, fn)
            if len(slist) < 2:
                raise _spec_err(f"`{head}` requires at least 2 states", ln, fn)
            if len(slist) > schema.limits["max_states"]:
                raise _spec_err(f"too many states ({len(slist)} > max_states={schema.limits['max_states']})", ln, fn)
            if len(set(slist)) != len(slist):
                raise _spec_err(f"duplicate state in `{head}`", ln, fn)
            states = slist
        elif canon == "initial":
            if seen_initial_dir:
                raise _spec_err(f"duplicate `{head}` directive", ln, fn)
            seen_initial_dir = True
            if not _IDENT_RE.fullmatch(rest):
                raise _spec_err(f"`{head}` expects one state name, got {rest!r}", ln, fn)
            initial_state = rest
        elif canon == "roles":
            if seen_roles_dir:
                raise _spec_err(f"duplicate `{head}` declaration", ln, fn)
            seen_roles_dir = True
            rlist = _parse_ident_list(rest, head, ln, fn)
            for r in rlist:
                _reject_double_underscore(r, "role", ln, fn)
            if len(rlist) > schema.limits["max_roles"]:
                raise _spec_err(f"too many roles ({len(rlist)} > max_roles={schema.limits['max_roles']})", ln, fn)
            if len(set(rlist)) != len(rlist):
                raise _spec_err(f"duplicate role in `{head}`", ln, fn)
            roles = rlist
        elif canon == "user":
            if ":" not in rest:
                raise _spec_err(f"`{head}` needs the form `{head} <name>: <r1>, ...`", ln, fn)
            uname_raw, r_raw = rest.split(":", 1)
            uname = uname_raw.strip()
            if not _IDENT_RE.fullmatch(uname):
                raise _spec_err(f"invalid user name {uname!r}", ln, fn)
            if "__" in uname:
                raise _spec_err(f"user name {uname!r} must not contain '__'", ln, fn)
            if uname in users:
                raise _spec_err(f"duplicate user {uname!r}", ln, fn)
            uroles = _parse_ident_list(r_raw, f"{head} {uname}", ln, fn)
            if len(set(uroles)) != len(uroles):
                raise _spec_err(f"duplicate role for user {uname!r}", ln, fn)
            users[uname] = tuple(uroles)
            if len(users) > schema.limits["max_users"]:
                raise _spec_err(f"too many users ({len(users)} > max_users={schema.limits['max_users']})", ln, fn)
        elif canon == "records":
            if seen_records_dir:
                raise _spec_err(f"duplicate `{head}` declaration", ln, fn)
            seen_records_dir = True
            reclist = _parse_ident_list(rest, head, ln, fn)
            for rec in reclist:
                _reject_double_underscore(rec, "record slot", ln, fn)
            if len(set(reclist)) != len(reclist):
                raise _spec_err(f"duplicate record slot in `{head}`", ln, fn)
            records = reclist
            if len(records) > schema.limits["max_records"]:
                raise _spec_err(
                    f"too many record slots ({len(records)} > max_records={schema.limits['max_records']})", ln, fn
                )
        elif canon == "flags":
            flist = _parse_ident_list(rest, head, ln, fn)
            for fl in flist:
                _reject_double_underscore(fl, "flag", ln, fn)
                if fl in flags:
                    raise _spec_err(f"duplicate flag {fl!r}", ln, fn)
                flags.append(fl)
        elif canon == "var":
            if not _IDENT_RE.fullmatch(rest):
                raise _spec_err(f"invalid bool variable name {rest!r}", ln, fn)
            _reject_double_underscore(rest, "bool variable", ln, fn)
            vars_bool.append(rest)
        elif canon == "counter":
            m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+(?:0\.\.)?(\d+)", rest)
            if not m:
                raise _spec_err(f"`{head}` needs `<name> <max>` (or `<name> 0..<max>`), got {rest!r}", ln, fn)
            cname, hi = m.group(1), int(m.group(2))
            _reject_double_underscore(cname, "counter", ln, fn)
            if hi < 1:
                raise _spec_err(f"`{head}` {cname!r} max must be >= 1, got {hi}", ln, fn)
            width = hi + 1
            if width > schema.limits["max_int_width"] or width > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"`{head}` {cname!r} range width ({width}) exceeds limit ({schema.limits['max_int_width']})", ln, fn
                )
            counters.append((cname, 0, hi))
        elif canon == "int":
            m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+(-?\d+)\.\.(-?\d+)", rest)
            if not m or int(m.group(2)) > int(m.group(3)):
                raise _spec_err(f"`{head}` needs `<name> lo..hi` with lo <= hi, got {rest!r}", ln, fn)
            iname, lo, hi = m.group(1), int(m.group(2)), int(m.group(3))
            _reject_double_underscore(iname, "int", ln, fn)
            width = hi - lo + 1
            if width > schema.limits["max_int_width"] or width > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"`{head}` {iname!r} range width ({width}) exceeds limit ({schema.limits['max_int_width']})", ln, fn
                )
            ints.append((iname, lo, hi))
        elif canon == "enum":
            if "=" not in rest:
                raise _spec_err(f"`{head}` needs `<name> = v1 | v2 | ...`", ln, fn)
            ename_raw, vals_raw = rest.split("=", 1)
            ename = ename_raw.strip()
            if not _IDENT_RE.fullmatch(ename):
                raise _spec_err(f"invalid enum name {ename!r}", ln, fn)
            _reject_double_underscore(ename, "enum", ln, fn)
            vals = [v.strip() for v in vals_raw.split("|")]
            if not vals or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in vals):
                raise _spec_err(f"invalid enum values in `{line}`", ln, fn)
            for v in vals:
                _reject_double_underscore(v, f"enum {ename!r} value", ln, fn)
            if len(set(vals)) != len(vals):
                raise _spec_err(f"duplicate value in enum {ename!r}", ln, fn)
            if len(vals) > schema.limits["max_enum_values"] or len(vals) > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"enum {ename!r} has {len(vals)} values (> max_enum_values={schema.limits['max_enum_values']})",
                    ln,
                    fn,
                )
            enums.append((ename, tuple(vals)))
        elif canon == "pool":
            if "{" not in rest:
                raise _spec_err(f"`{head}` needs `<name> <size> {{ <field>: <type> ... }}`", ln, fn)
            before_brace, after_brace = rest.split("{", 1)
            hdr_toks = before_brace.split()
            if len(hdr_toks) != 2:
                raise _spec_err(f"`{head}` needs `<name> <size> {{ ... }}`", ln, fn)
            pname, size_str = hdr_toks
            if not _IDENT_RE.fullmatch(pname):
                raise _spec_err(f"invalid pool name {pname!r}", ln, fn)
            _reject_double_underscore(pname, "pool", ln, fn)
            if pname in pools:
                raise _spec_err(f"duplicate pool {pname!r}", ln, fn)
            if not (size_str.isascii() and size_str.isdigit()):
                raise _spec_err(f"pool {pname!r} size must be a positive integer, got {size_str!r}", ln, fn)
            psize = int(size_str)
            if psize < 1 or psize > schema.limits["max_pool_size"]:
                raise _spec_err(
                    f"pool {pname!r} size ({psize}) must be in 1..{schema.limits['max_pool_size']}", ln, fn
                )
            if len(pools) + 1 > schema.limits["max_pools"]:
                raise _spec_err(
                    f"too many pools ({len(pools) + 1} > max_pools={schema.limits['max_pools']})", ln, fn
                )

            chunks: list[tuple[int | None, str | None, str]] = []
            if "}" in after_brace:
                if "{" in after_brace.split("}", 1)[0]:
                    raise _spec_err("nested '{' in `pool` block", ln, fn)
                body_part, trailing = after_brace.split("}", 1)
                if trailing.strip():
                    raise _spec_err(f"unexpected trailing text after '}}' in `pool`: {trailing.strip()!r}", ln, fn)
                if body_part.strip():
                    chunks.append((ln, fn, body_part))
            else:
                if after_brace.strip():
                    chunks.append((ln, fn, after_brace))
                closed = False
                while line_idx < len(resolved):
                    sl2 = resolved[line_idx]
                    line_idx += 1
                    t2 = _strip_line_comment(sl2.text).strip()
                    if not t2:
                        continue
                    if "}" in t2:
                        before_end, trailing = t2.split("}", 1)
                        if "{" in before_end:
                            raise _spec_err("nested '{' in `pool` block", sl2.line_no, sl2.file)
                        if trailing.strip():
                            raise _spec_err(
                                f"unexpected trailing text after '}}' in `pool`: {trailing.strip()!r}",
                                sl2.line_no,
                                sl2.file,
                            )
                        if before_end.strip():
                            chunks.append((sl2.line_no, sl2.file, before_end))
                        closed = True
                        break
                    if "{" in t2:
                        raise _spec_err("nested '{' in `pool` block", sl2.line_no, sl2.file)
                    chunks.append((sl2.line_no, sl2.file, t2))
                if not closed:
                    raise _spec_err(f"unclosed `pool` {pname!r} (missing '}}')", ln, fn)

            pfields: list[PoolFieldDef] = []
            pfield_map: dict[str, PoolFieldDef] = {}
            for fln, ffn, chunk in chunks:
                for seg in _split_pool_segments(chunk, fln, ffn):
                    pf = _parse_pool_field(seg, pname, fln, ffn)
                    if pf.name in pfield_map:
                        raise _spec_err(f"duplicate field {pf.name!r} in pool {pname!r}", fln, ffn)
                    pfields.append(pf)
                    pfield_map[pf.name] = pf
            if not pfields:
                raise _spec_err(f"pool {pname!r} must declare at least one field", ln, fn)
            if len(pfields) > schema.limits["max_pool_fields"]:
                raise _spec_err(
                    f"pool {pname!r} has {len(pfields)} fields (> max_pool_fields={schema.limits['max_pool_fields']})",
                    ln,
                    fn,
                )
            pools[pname] = PoolDef(pname, psize, tuple(pfields), pfield_map)
        elif canon == "queue":
            m_q = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+cap\s+(\d+)\s+of\s*\(([^()]*)\)", rest)
            if not m_q:
                raise _spec_err(f"`{head}` needs `<name> cap <C> of (v1, v2, ...)`, got {rest!r}", ln, fn)
            qname, qcap = m_q.group(1), int(m_q.group(2))
            _reject_double_underscore(qname, "queue", ln, fn)
            if qname in queues:
                raise _spec_err(f"duplicate queue {qname!r}", ln, fn)
            if qcap < 1 or qcap > schema.limits["max_queue_cap"]:
                raise _spec_err(
                    f"queue {qname!r} capacity ({qcap}) must be in 1..{schema.limits['max_queue_cap']}", ln, fn
                )
            if len(queues) + 1 > schema.limits["max_queues"]:
                raise _spec_err(
                    f"too many queues ({len(queues) + 1} > max_queues={schema.limits['max_queues']})", ln, fn
                )
            if qcap + 1 > schema.limits["max_int_width"] or qcap + 1 > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"queue {qname!r} capacity width ({qcap + 1}) exceeds max_int_width={schema.limits['max_int_width']}",
                    ln,
                    fn,
                )
            raw_items_q = [v.strip() for v in m_q.group(3).split(",")] if m_q.group(3).strip() else []
            if not raw_items_q or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in raw_items_q):
                raise _spec_err(f"invalid item list in queue {qname!r}: {rest!r}", ln, fn)
            if "none" in raw_items_q:
                raise _spec_err(f"queue {qname!r} item list must not contain reserved sentinel 'none'", ln, fn)
            for v in raw_items_q:
                _reject_double_underscore(v, f"queue {qname!r} item", ln, fn)
            if len(set(raw_items_q)) != len(raw_items_q):
                raise _spec_err(f"duplicate item in queue {qname!r}", ln, fn)
            if len(raw_items_q) + 1 > schema.limits["max_enum_values"] or len(raw_items_q) + 1 > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"queue {qname!r} has too many item types ({len(raw_items_q) + 1} > max_enum_values={schema.limits['max_enum_values']})",
                    ln,
                    fn,
                )
            queues[qname] = QueueDef(qname, qcap, tuple(raw_items_q))
        elif canon == "bag":
            m_b = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+cap\s+(\d+)\s+of\s*\(([^()]*)\)", rest)
            if not m_b:
                raise _spec_err(f"`{head}` needs `<name> cap <C> of (v1, v2, ...)`, got {rest!r}", ln, fn)
            bname, bcap = m_b.group(1), int(m_b.group(2))
            _reject_double_underscore(bname, "bag", ln, fn)
            if bname in bags:
                raise _spec_err(f"duplicate bag {bname!r}", ln, fn)
            if bcap < 1 or bcap > schema.limits["max_bag_cap"]:
                raise _spec_err(
                    f"bag {bname!r} capacity ({bcap}) must be in 1..{schema.limits['max_bag_cap']}", ln, fn
                )
            if len(bags) + 1 > schema.limits["max_bags"]:
                raise _spec_err(
                    f"too many bags ({len(bags) + 1} > max_bags={schema.limits['max_bags']})", ln, fn
                )
            if bcap + 1 > schema.limits["max_int_width"] or bcap + 1 > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"bag {bname!r} capacity width ({bcap + 1}) exceeds max_int_width={schema.limits['max_int_width']}",
                    ln,
                    fn,
                )
            raw_items_b = [v.strip() for v in m_b.group(3).split(",")] if m_b.group(3).strip() else []
            if not raw_items_b or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in raw_items_b):
                raise _spec_err(f"invalid item list in bag {bname!r}: {rest!r}", ln, fn)
            for v in raw_items_b:
                _reject_double_underscore(v, f"bag {bname!r} item", ln, fn)
            if len(set(raw_items_b)) != len(raw_items_b):
                raise _spec_err(f"duplicate item in bag {bname!r}", ln, fn)
            if len(raw_items_b) > schema.limits["max_bag_items"]:
                raise _spec_err(
                    f"bag {bname!r} has too many item types ({len(raw_items_b)} > max_bag_items={schema.limits['max_bag_items']})",
                    ln,
                    fn,
                )
            bags[bname] = BagDef(bname, bcap, tuple(raw_items_b))
        elif canon in ("assume", "rule"):
            if not rest:
                raise _spec_err(f"`{head}` requires an argument", ln, fn)
            assume_items.append((ln, fn, head, rest))
        else:
            if not rest:
                raise _spec_err(f"`{head}` requires an argument", ln, fn)
            raw_items[canon].append((ln, fn, rest))

    # Structural & semantic validation on declarations
    if schema.features["state_machine"]:
        if not states:
            raise _spec_err(f"missing required `{schema.keywords['states']}` declaration", None, source_name)
        if schema.features["initial_required"] and initial_state is None:
            raise _spec_err(f"missing required `{schema.keywords['initial']}` declaration", None, source_name)
    if initial_state is not None and initial_state not in states:
        raise _spec_err(
            f"unknown initial state {initial_state!r}" + _did_you_mean(initial_state, states), None, source_name
        )

    role_set = set(roles)
    for uname, uroles in users.items():
        if not roles:
            raise _spec_err(f"user {uname!r} declared without `{schema.keywords['roles']}`", None, source_name)
        for ur in uroles:
            if ur not in role_set:
                raise _spec_err(f"user {uname!r} holds unknown role {ur!r}" + _did_you_mean(ur, roles), None, source_name)
    if records and not users:
        raise _spec_err(f"`{schema.keywords['records']}` requires at least one `{schema.keywords['user']}`", None, source_name)

    pool_flags = sum(p.size for p in pools.values() for pf in p.fields if pf.kind == "bool")
    pool_ints = sum(p.size for p in pools.values() for pf in p.fields if pf.kind == "int")
    pool_enums = sum(p.size for p in pools.values() for pf in p.fields if pf.kind == "enum")
    queue_ints = len(queues)
    queue_enums = sum(q.cap for q in queues.values())
    bag_ints = sum(1 + len(b.items) for b in bags.values())

    total_flags = len(flags) + len(vars_bool) + pool_flags
    if total_flags > schema.limits["max_flags"]:
        raise _spec_err(
            f"too many boolean variables ({total_flags} > max_flags={schema.limits['max_flags']})",
            None,
            source_name,
        )
    total_ints = len(counters) + len(ints) + pool_ints + queue_ints + bag_ints
    if total_ints > schema.limits["max_ints"]:
        raise _spec_err(
            f"too many integer variables ({total_ints} > max_ints={schema.limits['max_ints']})",
            None,
            source_name,
        )
    total_enums = (1 if states else 0) + len(records) + len(enums) + pool_enums + queue_enums
    if total_enums > schema.limits["max_enums"]:
        raise _spec_err(
            f"too many enum variables ({total_enums} > max_enums={schema.limits['max_enums']})", None, source_name
        )

    # Check identifier disjointness & build VarDecls
    decls: list[VarDecl] = []
    decl_by_domain: dict[str, VarDecl] = {}
    used_xry_names: set[str] = set()
    reserved_vars = set(_RESERVED_BASE)
    if users or records:
        reserved_vars.update({"none", "actor", "has_role"})
    if schema.features["pools"]:
        reserved_vars.update({"forall", "exists", "count", "in"})
    if schema.features["queues"]:
        reserved_vars.add("none")
    active_container_kws: frozenset[str] = frozenset(
        (_QUEUE_CLAUSE_KEYWORDS if schema.features["queues"] else frozenset())
        | (_BAG_CLAUSE_KEYWORDS if schema.features["bags"] else frozenset())
    )
    if schema.features["state_machine"]:
        reserved_vars.add("state")
        reserved_vars.update(_CLAUSE_KEYWORDS - {"havoc", "apply"})
        if "havoc" in schema.keywords:
            reserved_vars.add(schema.keywords["havoc"])
        if "apply" in schema.keywords:
            reserved_vars.add(schema.keywords["apply"])
        reserved_vars.update(active_container_kws)

    def _add_decl(d: VarDecl) -> None:
        if d.domain_name in decl_by_domain:
            raise _spec_err(f"duplicate declaration of {d.domain_name!r}", None, source_name)
        if d.xry_name in used_xry_names:
            raise _spec_err(f"variable name {d.domain_name!r} collides in lowered IR", None, source_name)
        if d.domain_name != "state" and d.domain_name in reserved_vars:
            raise _spec_err(f"variable name {d.domain_name!r} is reserved in this domain", None, source_name)
        if not d.is_internal and d.domain_name in schema.expr_macros:
            raise _spec_err(
                f"variable name {d.domain_name!r} collides with expression macro {d.domain_name!r}",
                None,
                source_name,
            )
        if users and (d.domain_name in users or d.domain_name in role_set):
            raise _spec_err(f"variable name {d.domain_name!r} collides with a user or role", None, source_name)
        decl_by_domain[d.domain_name] = d
        used_xry_names.add(d.xry_name)
        decls.append(d)

    def _check_container_name(cname: str, kind_label: str) -> None:
        if cname in decl_by_domain:
            raise _spec_err(f"{kind_label} {cname!r} collides with declared variable", None, source_name)
        if cname in reserved_vars:
            raise _spec_err(f"{kind_label} name {cname!r} is reserved in this domain", None, source_name)
        if cname in schema.expr_macros:
            raise _spec_err(
                f"{kind_label} name {cname!r} collides with expression macro {cname!r}", None, source_name
            )
        if users and (cname in users or cname in role_set):
            raise _spec_err(f"{kind_label} name {cname!r} collides with a user or role", None, source_name)

    if states:
        _add_decl(VarDecl("state", "wf_state", "state", tuple(states), tuple(f"st_{s}" for s in states)))
    for f in flags:
        _add_decl(VarDecl(f, f"flg_{f}", "flag"))
    for v in vars_bool:
        _add_decl(VarDecl(v, f"var_{v}", "var"))
    for cname, lo, hi in counters:
        vals = tuple(range(lo, hi + 1))
        _add_decl(VarDecl(cname, f"cnt_{cname}", "counter", vals, vals))
    for iname, lo, hi in ints:
        vals = tuple(range(lo, hi + 1))
        _add_decl(VarDecl(iname, f"int_{iname}", "int", vals, vals))
    for ename, vals in enums:
        _add_decl(VarDecl(ename, f"enm_{ename}", "enum", vals, tuple(f"ev_{v}" for v in vals)))
    u_order = list(users.keys())
    for rname in records:
        rec_vals = ("none", *u_order)
        _add_decl(VarDecl(rname, f"rec_{rname}", "record", rec_vals, tuple(f"u_{u}" for u in rec_vals)))

    for pname, pool in pools.items():
        _check_container_name(pname, "pool")
        if pname in queues or pname in bags:
            raise _spec_err(f"pool {pname!r} collides with queue/bag name", None, source_name)
        for idx in range(pool.size):
            for pf in pool.fields:
                dn = f"{pname}__{idx}__{pf.name}"
                xn = f"pl_{len(pname)}_{pname}__{idx}__{pf.name}"
                if pf.kind == "bool":
                    _add_decl(VarDecl(dn, xn, "var", is_internal=True))
                elif pf.kind == "enum":
                    _add_decl(VarDecl(dn, xn, "enum", pf.values, tuple(f"ev_{v}" for v in pf.values), is_internal=True))
                else:
                    vals = tuple(range(pf.values[0], pf.values[1] + 1))
                    _add_decl(VarDecl(dn, xn, "int", vals, vals, is_internal=True))

    for qname, q in queues.items():
        _check_container_name(qname, "queue")
        if qname in bags:
            raise _spec_err(f"queue {qname!r} collides with bag name", None, source_name)
        len_vals = tuple(range(0, q.cap + 1))
        _add_decl(
            VarDecl(f"{qname}__len", f"q_{len(qname)}_{qname}__len", "int", len_vals, len_vals, is_internal=True, is_container_internal=True)
        )
        slot_vals = ("none", *q.items)
        slot_xvals = tuple(f"ev_{v}" for v in slot_vals)
        for k in range(q.cap):
            _add_decl(
                VarDecl(
                    f"{qname}__slot_{k}",
                    f"q_{len(qname)}_{qname}__slot_{k}",
                    "enum",
                    slot_vals,
                    slot_xvals,
                    is_internal=True,
                    is_container_internal=True,
                )
            )

    for bname, b in bags.items():
        _check_container_name(bname, "bag")
        cnt_vals = tuple(range(0, b.cap + 1))
        _add_decl(
            VarDecl(f"{bname}__len", f"b_{len(bname)}_{bname}__len", "int", cnt_vals, cnt_vals, is_internal=True, is_container_internal=True)
        )
        for item in b.items:
            _add_decl(
                VarDecl(
                    f"{bname}__cnt_{item}",
                    f"b_{len(bname)}_{bname}__cnt_{item}",
                    "int",
                    cnt_vals,
                    cnt_vals,
                    is_internal=True,
                    is_container_internal=True,
                )
            )

    if not decls:
        raise _spec_err("spec declares no state variables", None, source_name)

    state_set = set(states)
    user_set = set(users)
    rec_set = set(records)

    if mode in ("ltl", "ltl_complete") and steps < 1:
        raise _spec_err(f"`mode {mode}` requires `{schema.keywords['steps']} >= 1` for lasso loop detection", *steps_loc)

    used_expr_macros: list[str] = []
    used_effect_macros: list[str] = []
    xry_to_domain: dict[str, str] = {d.xry_name: d.domain_name for d in decls}

    all_spec_idents: set[str] = (
        set(_RESERVED_BASE)
        | set(CANONICAL_KEYWORDS)
        | set(schema.keywords.values())
        | set(decl_by_domain)
        | state_set
        | role_set
        | user_set
        | rec_set
        | set(pools)
        | set(queues)
        | set(bags)
        | set(schema.properties)
        | set(schema.expr_macros)
        | set(schema.effect_macros)
    )
    for sl_item in resolved:
        all_spec_idents.update(_IDENT_RE.findall(sl_item.text))
    for pm_item in schema.properties.values():
        for ts in (pm_item.expr, pm_item.trigger, pm_item.goal):
            if ts:
                all_spec_idents.update(_IDENT_RE.findall(ts))
    for em_item in schema.expr_macros.values():
        all_spec_idents.update(_IDENT_RE.findall(em_item.expr))
    for ef_item in schema.effect_macros.values():
        for cts in ef_item.clauses:
            all_spec_idents.update(_IDENT_RE.findall(cts))
    for def_list in (schema.defaults_assumes, schema.defaults_forbids, schema.defaults_fair):
        for ds in def_list:
            all_spec_idents.update(_IDENT_RE.findall(ds))

    _fresh_bv_counter = [0]

    def _alloc_fresh_bv(prefix: str = "_mbv") -> str:
        while True:
            cand = f"{prefix}{_fresh_bv_counter[0]}"
            _fresh_bv_counter[0] += 1
            if cand not in all_spec_idents:
                all_spec_idents.add(cand)
                return cand

    def _make_expr_parser(
        expr_str: str,
        ln: int | None,
        fn: str | None,
        where: str,
        *,
        allow_next: bool = False,
        allow_actor: bool = False,
        tmap: dict[str, TransitionMeta] | None = None,
        act_names: set[str] | None = None,
        bound_vars: dict[str, tuple[str, int]] | None = None,
    ) -> _ExprParser:
        return _ExprParser(
            expr_str,
            decl_by_domain,
            allow_next=allow_next,
            allow_actor=allow_actor,
            states=state_set,
            roles=role_set,
            users=user_set,
            records=rec_set,
            transition_map=tmap,
            action_xry_names=act_names or set(),
            ln=ln,
            fn=fn,
            where=where,
            pools=pools,
            queues=queues,
            bags=bags,
            bound_vars=bound_vars,
            pools_enabled=bool(schema.features["pools"]),
            queues_enabled=bool(schema.features["queues"]),
            bags_enabled=bool(schema.features["bags"]),
            expr_macros=schema.expr_macros,
            used_expr_macros=used_expr_macros,
            alloc_fresh_bv=_alloc_fresh_bv,
            expr_macro_overrides=expr_macro_overrides,
        )

    def _parse_expr(
        expr_str: str,
        ln: int | None,
        fn: str | None,
        where: str,
        *,
        allow_next: bool = False,
        allow_actor: bool = False,
        tmap: dict[str, TransitionMeta] | None = None,
        act_names: set[str] | None = None,
        bound_vars: dict[str, tuple[str, int]] | None = None,
    ) -> tuple[BoolExpr, set[str]]:
        p = _make_expr_parser(
            expr_str,
            ln,
            fn,
            where,
            allow_next=allow_next,
            allow_actor=allow_actor,
            tmap=tmap,
            act_names=act_names,
            bound_vars=bound_vars,
        )
        return p.parse_full()

    # Initializations (initial state, flags=false, counters=0, records=none, pool/queue/bag defaults, plus explicit init)
    inits: list[BoolExpr] = []
    if initial_state is not None:
        inits.append(StateEq(initial_state, positive=True))
    if schema.features["flags_init_false"]:
        for f in flags:
            inits.append(BoolRef(f, positive=False))
    for cname, lo, hi in counters:
        init_v = 0 if lo <= 0 <= hi else lo
        inits.append(IntCmp("==", IVar(cname), IConst(init_v)))
    for rname in records:
        inits.append(RecEqUser(rname, "none", positive=True))
    for pname, pool in pools.items():
        for idx in range(pool.size):
            for pf in pool.fields:
                if pf.default is None:
                    continue
                dn = f"{pname}__{idx}__{pf.name}"
                if pf.kind == "bool":
                    inits.append(BoolRef(dn, positive=bool(pf.default)))
                elif pf.kind == "enum":
                    inits.append(EnumEq(dn, pf.default, positive=True))
                else:
                    inits.append(IntCmp("==", IVar(dn), IConst(int(pf.default))))
    for qname, q in queues.items():
        inits.append(IntCmp("==", IVar(f"{qname}__len"), IConst(0)))
        for k in range(q.cap):
            inits.append(EnumEq(f"{qname}__slot_{k}", "none", positive=True))
    for bname, b in bags.items():
        inits.append(IntCmp("==", IVar(f"{bname}__len"), IConst(0)))
        for item in b.items:
            inits.append(IntCmp("==", IVar(f"{bname}__cnt_{item}"), IConst(0)))
    for ln, fn, e_str in raw_items["init"]:
        e_ast, _ = _parse_expr(e_str, ln, fn, schema.keywords["init"])
        inits.append(e_ast)

    # Assumptions (`assume` / `rule` + `[defaults].assumes`)
    assumes: list[BoolExpr] = []
    for e_str in schema.defaults_assumes:
        e_ast, _ = _parse_expr(_alpha_rename_template(e_str, _alloc_fresh_bv), None, str(schema.path), "defaults.assumes")
        assumes.append(e_ast)
    for ln, fn, kw_used, e_str in assume_items:
        e_ast, _ = _parse_expr(e_str, ln, fn, kw_used)
        assumes.append(e_ast)

    # Parse `transition` and `action` declarations
    seen_tr_names: set[str] = set()
    seen_inst_names: set[str] = set()
    parsed_transitions: list[
        tuple[int, str | None, str, str, str, str, tuple[str, ...], BoolExpr, list[BoolExpr], set[str], tuple[str, ...]]
    ] = []
    raw_actions: list[tuple[str, ActionDef]] = []  # (parent_name, ActionDef)
    param_tr_instances: dict[str, list[str]] = {}

    def _parse_tr_params(raw_hdr: str, kind_kw: str, ln: int | None, fn: str | None) -> tuple[str, list[tuple[str, str]]]:
        s = raw_hdr.strip()
        if "(" not in s:
            return s, []
        if not schema.features["pools"]:
            raise _spec_err(f"parameterized `{kind_kw}` requires `pools` feature to be enabled", ln, fn)
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(([^()]*)\)", s)
        if not m:
            raise _spec_err(f"invalid parameterized `{kind_kw}` header {s!r}", ln, fn)
        base_name = m.group(1)
        plist_raw = m.group(2).strip()
        if not plist_raw:
            raise _spec_err(f"`{kind_kw}` {base_name!r} parameter list cannot be empty", ln, fn)
        params: list[tuple[str, str]] = []
        seen_pv: set[str] = set()
        for part in plist_raw.split(","):
            mp = re.fullmatch(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s+in\s+([A-Za-z_][A-Za-z0-9_]*)\s*", part)
            if not mp:
                raise _spec_err(f"`{kind_kw}` {base_name!r} parameter must have `<var> in <pool>`, got {part.strip()!r}", ln, fn)
            vname, pname = mp.group(1), mp.group(2)
            _reject_double_underscore(vname, f"`{kind_kw}` parameter", ln, fn)
            if vname in seen_pv:
                raise _spec_err(f"duplicate parameter {vname!r} in `{kind_kw}` {base_name!r}", ln, fn)
            if (
                vname in reserved_vars
                or vname in decl_by_domain
                or vname in pools
                or vname in queues
                or vname in bags
                or vname in schema.expr_macros
                or vname in state_set
                or vname in role_set
                or vname in user_set
                or vname in rec_set
            ):
                raise _spec_err(f"parameter {vname!r} in `{kind_kw}` {base_name!r} collides with reserved or declared symbol", ln, fn)
            if pname not in pools:
                raise _spec_err(
                    f"`{kind_kw}` {base_name!r}: unknown pool {pname!r}" + _did_you_mean(pname, pools), ln, fn
                )
            seen_pv.add(vname)
            params.append((vname, pname))
        return base_name, params

    def _parse_target_list(text: str, what: str, bound_vars: dict[str, tuple[str, int]], ln: int | None, fn: str | None) -> list[str]:
        parts = _split_target_refs(text)
        if not parts:
            raise _spec_err(f"`{what}` expects at least one target", ln, fn)
        return [_resolve_target_ref_name(p, what, pools, bound_vars, ln, fn) for p in parts]

    def _expand_clause_bundle(
        who_label: str,
        clauses: dict[str, str],
        container_ops: list[tuple[str, str]],
        apply_calls: list[str],
        bound_vars: dict[str, tuple[str, int]],
        *,
        allow_actor: bool,
        ln: int | None,
        fn: str | None,
        stack: tuple[str, ...] = (),
    ) -> tuple[dict[str, list[tuple[str, dict[str, tuple[str, int]]]]], list[tuple[str, str]]]:
        grouped: dict[str, list[tuple[str, dict[str, tuple[str, int]]]]] = {}
        local_bvs = dict(bound_vars)
        for k, v in clauses.items():
            grouped.setdefault(k, []).append((v, local_bvs))
        all_cops = list(container_ops)
        apply_kw_surf = schema.keywords.get("apply", "apply")
        for ac in apply_calls:
            parsed_call = _split_balanced_call(ac)
            if parsed_call is None:
                raise _spec_err(f"{who_label}: invalid `{apply_kw_surf}` call {ac!r}", ln, fn)
            ename, raw_args = parsed_call
            if ename not in schema.effect_macros:
                raise _spec_err(
                    f"{who_label}: unknown effect macro {ename!r}" + _did_you_mean(ename, schema.effect_macros),
                    ln,
                    fn,
                )
            if ename in stack:
                chain = " -> ".join([*stack, ename])
                raise _spec_err(f"{who_label}: cyclic `{apply_kw_surf}` reference: {chain}", ln, fn)
            emacro = schema.effect_macros[ename]
            subs = _validate_macro_args(
                ename,
                emacro.params,
                emacro.distinct_params,
                raw_args,
                decl_by_domain=decl_by_domain,
                states=state_set,
                roles=role_set,
                users=user_set,
                records=rec_set,
                pools=pools,
                queues=queues,
                bags=bags,
                bound_vars=local_bvs,
                parse_expr_fn=lambda e_s, w_s: _parse_expr(
                    e_s, ln, fn, w_s, allow_next=True, allow_actor=allow_actor, bound_vars=local_bvs
                ),
                allow_slot_refs=True,
                ln=ln,
                fn=fn,
            )
            if ename not in used_effect_macros:
                used_effect_macros.append(ename)
            if ename in disabled_effect_macros:
                continue

            callee_bvs: dict[str, tuple[str, int]] = {}
            if local_bvs and subs:
                non_bv_lhs = {"state", "actor"} | set(decl_by_domain) | rec_set
                bv_rename = {bv: _alloc_fresh_bv("_cbv") for bv in local_bvs}
                for bv, cbv in bv_rename.items():
                    callee_bvs[cbv] = local_bvs[bv]
                subs = {
                    pk: _rename_caller_bound_vars_in_arg(pv, bv_rename, non_bv_lhs, ln, fn)
                    for pk, pv in subs.items()
                }

            for cl_tmpl in emacro.clauses:
                alpha_cl = _alpha_rename_template(cl_tmpl, _alloc_fresh_bv)
                cl_exp = re.sub(r"\{([^{}]+)\}", lambda m: subs[m.group(1)], alpha_cl)
                sub_cl, sub_cops, sub_applies = _parse_transition_clauses(
                    cl_exp,
                    ln,
                    fn,
                    container_kws=active_container_kws,
                    havoc_kw=schema.keywords.get("havoc"),
                    apply_kw=schema.keywords.get("apply"),
                )
                sub_grouped, sub_all_cops = _expand_clause_bundle(
                    who_label,
                    sub_cl,
                    sub_cops,
                    sub_applies,
                    callee_bvs,
                    allow_actor=allow_actor,
                    ln=ln,
                    fn=fn,
                    stack=(*stack, ename),
                )
                for sk, sv_list in sub_grouped.items():
                    grouped.setdefault(sk, []).extend(sv_list)
                all_cops.extend(sub_all_cops)
        return grouped, all_cops

    def _compile_clauses(
        who_label: str,
        clauses: dict[str, str],
        container_ops: list[tuple[str, str]],
        apply_calls: list[str],
        bound_vars: dict[str, tuple[str, int]],
        *,
        allow_actor: bool,
        allow_records: bool,
        guard_parts: list[BoolExpr],
        eff_parts: list[BoolExpr],
        mod_xry: set[str],
        ln: int | None,
        fn: str | None,
    ) -> list[str]:
        grouped, all_container_ops = _expand_clause_bundle(
            who_label,
            clauses,
            container_ops,
            apply_calls,
            bound_vars,
            allow_actor=allow_actor,
            ln=ln,
            fn=fn,
        )
        for wv, w_bvs in grouped.get("when", ()):
            w_ast, _ = _parse_expr(
                wv,
                ln,
                fn,
                f"{who_label} when",
                allow_next=False,
                allow_actor=allow_actor,
                bound_vars=w_bvs,
            )
            guard_parts.append(w_ast)

        set_bools: set[str] = set()
        for sv, s_bvs in grouped.get("set", ()):
            set_bools.update(_parse_target_list(sv, "set", s_bvs, ln, fn))
        clr_bools: set[str] = set()
        for cv, c_bvs in grouped.get("clear", ()):
            clr_bools.update(_parse_target_list(cv, "clear", c_bvs, ln, fn))
        overlap_b = sorted(set_bools & clr_bools)
        if overlap_b:
            raise _spec_err(f"{who_label} both sets and clears {', '.join(overlap_b)}", ln, fn)
        for bname in sorted(set_bools | clr_bools):
            bd = decl_by_domain.get(bname)
            if bd is None or bd.kind not in ("flag", "var"):
                raise _spec_err(f"{who_label}: unknown boolean {bname!r}", ln, fn)
            mod_xry.add(bd.xry_name)
            eff_parts.append(BoolRef(bname, positive=(bname in set_bools), is_next=True))

        inc_ints = [t for iv, i_bvs in grouped.get("inc", ()) for t in _parse_target_list(iv, "inc", i_bvs, ln, fn)]
        dec_ints = [t for dv, d_bvs in grouped.get("dec", ()) for t in _parse_target_list(dv, "dec", d_bvs, ln, fn)]
        rst_ints = [t for rv, r_bvs in grouped.get("reset", ()) for t in _parse_target_list(rv, "reset", r_bvs, ln, fn)]
        seen_int_ops: set[str] = set()
        for kind_op, lst in (("inc", inc_ints), ("dec", dec_ints), ("reset", rst_ints)):
            for iname in lst:
                if iname in seen_int_ops:
                    raise _spec_err(f"{who_label} modifies counter/int {iname!r} multiple times", ln, fn)
                seen_int_ops.add(iname)
                id_decl = decl_by_domain.get(iname)
                if id_decl is None or id_decl.kind not in ("counter", "int"):
                    raise _spec_err(f"{who_label}: unknown counter/int {iname!r}", ln, fn)
                lo, hi = id_decl.values[0], id_decl.values[-1]
                mod_xry.add(id_decl.xry_name)
                if kind_op == "inc":
                    guard_parts.append(IntCmp("<", IVar(iname), IConst(hi)))
                    eff_parts.append(IntCmp("==", IVar(iname, is_next=True), IBin("+", IVar(iname), IConst(1))))
                elif kind_op == "dec":
                    guard_parts.append(IntCmp(">", IVar(iname), IConst(lo)))
                    eff_parts.append(IntCmp("==", IVar(iname, is_next=True), IBin("-", IVar(iname), IConst(1))))
                else:
                    rval = 0 if lo <= 0 <= hi else lo
                    eff_parts.append(IntCmp("==", IVar(iname, is_next=True), IConst(rval)))

        rec_slots: list[str] = []
        for rv, _r_bvs in grouped.get("record", ()):
            for sname in _parse_ident_list(rv, "record", ln, fn):
                if sname not in rec_slots:
                    rec_slots.append(sname)
        clr_rec_slots: list[str] = []
        for rv, _cr_bvs in grouped.get("clear_record", ()):
            for sname in _parse_ident_list(rv, "clear_record", ln, fn):
                if sname not in clr_rec_slots:
                    clr_rec_slots.append(sname)
        if (rec_slots or clr_rec_slots) and not allow_records:
            raise _spec_err(f"`record`/`clear_record` require at least one `{schema.keywords['user']}`", ln, fn)
        overlap_r = sorted(set(rec_slots) & set(clr_rec_slots))
        if overlap_r:
            raise _spec_err(f"{who_label} both records and clears {', '.join(overlap_r)}", ln, fn)
        for sname in rec_slots + clr_rec_slots:
            if sname not in rec_set:
                raise _spec_err(f"{who_label}: unknown record slot {sname!r}", ln, fn)
            mod_xry.add(decl_by_domain[sname].xry_name)
        for sname in clr_rec_slots:
            eff_parts.append(RecEqUser(sname, "none", positive=True, is_next=True))

        seen_containers: set[str] = set()
        for kw, val in all_container_ops:
            toks = [p for p in val.replace(",", " ").split() if p]
            if not toks:
                raise _spec_err(f"{who_label}: `{kw}` requires a container name", ln, fn)
            cname = toks[0]
            if cname in seen_containers:
                raise _spec_err(f"{who_label} modifies container {cname!r} multiple times", ln, fn)
            seen_containers.add(cname)

            if kw == "enqueue":
                if len(toks) != 2:
                    raise _spec_err(f"{who_label}: `enqueue` needs `<queue|bag> <item>`, got {val!r}", ln, fn)
                item = toks[1]
                if cname in queues:
                    q = queues[cname]
                    if item not in q.items:
                        raise _spec_err(
                            f"{who_label}: unknown item {item!r} for queue {cname!r}" + _did_you_mean(item, q.items),
                            ln,
                            fn,
                        )
                    len_dn = f"{cname}__len"
                    mod_xry.add(decl_by_domain[len_dn].xry_name)
                    guard_parts.append(IntCmp("<", IVar(len_dn), IConst(q.cap)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("+", IVar(len_dn), IConst(1))))
                    for k in range(q.cap):
                        slot_dn = f"{cname}__slot_{k}"
                        mod_xry.add(decl_by_domain[slot_dn].xry_name)
                        eff_parts.append(
                            BImp(IntCmp("==", IVar(len_dn), IConst(k)), EnumEq(slot_dn, item, positive=True, is_next=True))
                        )
                        eff_parts.append(BImp(IntCmp("!=", IVar(len_dn), IConst(k)), UnchangedExpr((slot_dn,))))
                elif cname in bags:
                    b = bags[cname]
                    if item not in b.items:
                        raise _spec_err(
                            f"{who_label}: unknown item {item!r} for bag {cname!r}" + _did_you_mean(item, b.items),
                            ln,
                            fn,
                        )
                    len_dn = f"{cname}__len"
                    cnt_dn = f"{cname}__cnt_{item}"
                    mod_xry.add(decl_by_domain[len_dn].xry_name)
                    mod_xry.add(decl_by_domain[cnt_dn].xry_name)
                    guard_parts.append(IntCmp("<", IVar(len_dn), IConst(b.cap)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("+", IVar(len_dn), IConst(1))))
                    eff_parts.append(IntCmp("==", IVar(cnt_dn, is_next=True), IBin("+", IVar(cnt_dn), IConst(1))))
                else:
                    raise _spec_err(
                        f"{who_label}: unknown queue/bag {cname!r}" + _did_you_mean(cname, set(queues) | set(bags)),
                        ln,
                        fn,
                    )
            elif kw == "dequeue":
                if cname in queues:
                    if len(toks) not in (1, 2):
                        raise _spec_err(f"{who_label}: `dequeue` on queue needs `<queue> [<item>]`, got {val!r}", ln, fn)
                    q = queues[cname]
                    len_dn = f"{cname}__len"
                    mod_xry.add(decl_by_domain[len_dn].xry_name)
                    guard_parts.append(IntCmp(">", IVar(len_dn), IConst(0)))
                    if len(toks) == 2:
                        item = toks[1]
                        if item not in q.items:
                            raise _spec_err(
                                f"{who_label}: unknown item {item!r} for queue {cname!r}" + _did_you_mean(item, q.items),
                                ln,
                                fn,
                            )
                        guard_parts.append(EnumEq(f"{cname}__slot_0", item, positive=True))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("-", IVar(len_dn), IConst(1))))
                    for k in range(q.cap - 1):
                        s_cur = f"{cname}__slot_{k}"
                        s_nxt = f"{cname}__slot_{k + 1}"
                        mod_xry.add(decl_by_domain[s_cur].xry_name)
                        eff_parts.append(EnumEqEnum(s_cur, s_nxt, positive=True, is_next1=True, is_next2=False))
                    last_s = f"{cname}__slot_{q.cap - 1}"
                    mod_xry.add(decl_by_domain[last_s].xry_name)
                    eff_parts.append(EnumEq(last_s, "none", positive=True, is_next=True))
                elif cname in bags:
                    if len(toks) != 2:
                        raise _spec_err(f"{who_label}: `dequeue` on bag {cname!r} needs `dequeue {cname} <item>`", ln, fn)
                    item = toks[1]
                    b = bags[cname]
                    if item not in b.items:
                        raise _spec_err(
                            f"{who_label}: unknown item {item!r} for bag {cname!r}" + _did_you_mean(item, b.items),
                            ln,
                            fn,
                        )
                    len_dn = f"{cname}__len"
                    cnt_dn = f"{cname}__cnt_{item}"
                    mod_xry.add(decl_by_domain[len_dn].xry_name)
                    mod_xry.add(decl_by_domain[cnt_dn].xry_name)
                    guard_parts.append(IntCmp(">", IVar(cnt_dn), IConst(0)))
                    guard_parts.append(IntCmp(">", IVar(len_dn), IConst(0)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("-", IVar(len_dn), IConst(1))))
                    eff_parts.append(IntCmp("==", IVar(cnt_dn, is_next=True), IBin("-", IVar(cnt_dn), IConst(1))))
                else:
                    raise _spec_err(
                        f"{who_label}: unknown queue/bag {cname!r}" + _did_you_mean(cname, set(queues) | set(bags)),
                        ln,
                        fn,
                    )
            elif kw in ("drop", "duplicate"):
                if len(toks) != 2:
                    raise _spec_err(f"{who_label}: `{kw}` needs `<bag> <item>`, got {val!r}", ln, fn)
                if cname not in bags:
                    raise _spec_err(f"{who_label}: unknown bag {cname!r}" + _did_you_mean(cname, bags), ln, fn)
                b = bags[cname]
                item = toks[1]
                if item not in b.items:
                    raise _spec_err(
                        f"{who_label}: unknown item {item!r} for bag {cname!r}" + _did_you_mean(item, b.items),
                        ln,
                        fn,
                    )
                len_dn = f"{cname}__len"
                cnt_dn = f"{cname}__cnt_{item}"
                mod_xry.add(decl_by_domain[len_dn].xry_name)
                mod_xry.add(decl_by_domain[cnt_dn].xry_name)
                if kw == "drop":
                    guard_parts.append(IntCmp(">", IVar(cnt_dn), IConst(0)))
                    guard_parts.append(IntCmp(">", IVar(len_dn), IConst(0)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("-", IVar(len_dn), IConst(1))))
                    eff_parts.append(IntCmp("==", IVar(cnt_dn, is_next=True), IBin("-", IVar(cnt_dn), IConst(1))))
                else:
                    guard_parts.append(IntCmp(">", IVar(cnt_dn), IConst(0)))
                    guard_parts.append(IntCmp("<", IVar(len_dn), IConst(b.cap)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("+", IVar(len_dn), IConst(1))))
                    eff_parts.append(IntCmp("==", IVar(cnt_dn, is_next=True), IBin("+", IVar(cnt_dn), IConst(1))))

        structured_mod_xry = set(mod_xry)
        seen_do_xry: set[str] = set()
        seen_do_containers: set[str] = set()
        for dv, d_bvs in grouped.get("do", ()):
            do_p = _make_expr_parser(dv, ln, fn, f"{who_label} do", allow_next=True, bound_vars=d_bvs)
            do_expr, do_mods = do_p.parse_full()
            do_containers = do_p.next_containers
            overlap_struct = sorted(do_mods & structured_mod_xry)
            if overlap_struct:
                dom_nm = xry_to_domain.get(overlap_struct[0], overlap_struct[0])
                raise _spec_err(f"{who_label} updates {dom_nm!r} in both structured clause and `do`", ln, fn)
            overlap_cont = sorted(do_containers & seen_containers)
            if overlap_cont:
                raise _spec_err(
                    f"{who_label} modifies container {overlap_cont[0]!r} in both container clause and `do`", ln, fn
                )
            overlap_do = sorted(do_mods & seen_do_xry)
            if overlap_do:
                dom_nm = xry_to_domain.get(overlap_do[0], overlap_do[0])
                raise _spec_err(f"{who_label} updates {dom_nm!r} in multiple `do` clauses", ln, fn)
            overlap_do_cont = sorted(do_containers & seen_do_containers)
            if overlap_do_cont:
                raise _spec_err(
                    f"{who_label} references `next.{overlap_do_cont[0]}` in multiple `do` clauses", ln, fn
                )
            seen_do_xry.update(do_mods)
            seen_do_containers.update(do_containers)
            mod_xry.update(do_mods)
            eff_parts.append(do_expr)

        if "havoc" in grouped:
            havoc_kw_surf = schema.keywords.get("havoc", "havoc")
            explicit_mod_xry = set(mod_xry)
            havoc_targets = [
                t
                for hv, h_bvs in grouped["havoc"]
                for t in _parse_target_list(hv, havoc_kw_surf, h_bvs, ln, fn)
            ]
            for hname in havoc_targets:
                hd = decl_by_domain.get(hname)
                if (
                    hd is None
                    or hd.is_container_internal
                    or hd.kind not in ("flag", "var", "counter", "int", "enum", "record")
                ):
                    if hname in pools or hname in queues or hname in bags:
                        raise _spec_err(
                            f"{who_label}: `{havoc_kw_surf}` cannot target container/pool {hname!r} directly; use `<pool>[idx].<field>`",
                            ln,
                            fn,
                        )
                    cands = [
                        k
                        for k, d in decl_by_domain.items()
                        if not d.is_internal and d.kind in ("flag", "var", "counter", "int", "enum", "record")
                    ]
                    raise _spec_err(
                        f"{who_label}: `{havoc_kw_surf}` target {hname!r} is not a mutable state variable"
                        + (_did_you_mean(hname, cands) if hd is None else ""),
                        ln,
                        fn,
                    )
                if hd.xry_name in explicit_mod_xry:
                    raise _spec_err(
                        f"{who_label}: variable {hname!r} cannot be both explicitly updated and in `{havoc_kw_surf}`",
                        ln,
                        fn,
                    )
                mod_xry.add(hd.xry_name)

        return rec_slots

    for ln, fn, body in raw_items["transition"]:
        if ":" not in body:
            raise _spec_err(f"`{schema.keywords['transition']}` needs `<name>: <src> -> <dst> ...`", ln, fn)
        tname_raw, rest_tr = body.split(":", 1)
        tname, tr_params = _parse_tr_params(tname_raw, schema.keywords["transition"], ln, fn)
        if not _IDENT_RE.fullmatch(tname):
            raise _spec_err(f"invalid transition name {tname!r}", ln, fn)
        _reject_double_underscore(tname, "transition name", ln, fn)
        if (
            tname in seen_tr_names
            or tname in seen_inst_names
            or tname in decl_by_domain
            or tname in user_set
            or tname in role_set
            or tname in pools
            or tname in queues
            or tname in bags
        ):
            raise _spec_err(f"transition name {tname!r} is already used", ln, fn)
        seen_tr_names.add(tname)

        if "->" not in rest_tr:
            raise _spec_err(f"transition {tname!r} needs `<src> -> <dst>`", ln, fn)
        src_raw, after_arrow = rest_tr.split("->", 1)
        src = src_raw.strip()
        if src != "*" and src not in state_set:
            raise _spec_err(f"transition {tname!r}: unknown source state {src!r}" + _did_you_mean(src, states), ln, fn)
        after_toks = after_arrow.strip().split(None, 1)
        if not after_toks:
            raise _spec_err(f"transition {tname!r}: missing destination state after `->`", ln, fn)
        dst = after_toks[0]
        if dst != "*" and dst not in state_set:
            raise _spec_err(f"transition {tname!r}: unknown target state {dst!r}" + _did_you_mean(dst, states), ln, fn)
        tail = after_toks[1].strip() if len(after_toks) > 1 else ""

        tr_roles: list[str] = []
        havoc_kws = {schema.keywords["havoc"]} if "havoc" in schema.keywords else set()
        apply_kws = {schema.keywords["apply"]} if "apply" in schema.keywords else set()
        if tail.startswith("by ") or tail == "by":
            after_by = tail[2:].strip()
            clause_pos = len(after_by)
            for kw in (_CLAUSE_KEYWORDS - {"havoc", "apply"}) | havoc_kws | apply_kws | active_container_kws:
                m_kw = re.search(rf"(?:^|\s){kw}(?:\s|$)", after_by)
                if m_kw and m_kw.start() < clause_pos:
                    clause_pos = m_kw.start()
            role_part = after_by[:clause_pos].strip()
            tail = after_by[clause_pos:].strip()
            if not roles:
                raise _spec_err(f"transition {tname!r} uses `by` without `{schema.keywords['roles']}`", ln, fn)
            tr_roles = _parse_ident_list(role_part, f"transition {tname} by", ln, fn)
            for r in tr_roles:
                if r not in role_set:
                    raise _spec_err(f"transition {tname!r}: unknown role {r!r}" + _did_you_mean(r, roles), ln, fn)
            if not users and len(tr_roles) > 1:
                raise _spec_err(
                    f"transition {tname!r}: multiple roles in `by` require at least one `{schema.keywords['user']}` declaration",
                    ln,
                    fn,
                )
        elif roles:
            raise _spec_err(f"transition {tname!r} requires `by <role>`", ln, fn)

        clauses, container_ops, apply_calls = _parse_transition_clauses(
            tail,
            ln,
            fn,
            container_kws=active_container_kws,
            havoc_kw=schema.keywords.get("havoc"),
            apply_kw=schema.keywords.get("apply"),
        )
        combos = list(itertools.product(*(range(pools[pn].size) for _vn, pn in tr_params))) if tr_params else [()]
        if len(parsed_transitions) + len(combos) > schema.limits["max_transitions"] and not users:
            raise _spec_err(
                f"too many transitions/actions (>{schema.limits['max_transitions']})",
                ln,
                fn,
            )
        for combo in combos:
            bound = {vn: (pn, idx) for (vn, pn), idx in zip(tr_params, combo)}
            inst_name = tname if not tr_params else f"{tname}__{'__'.join(str(idx) for idx in combo)}"
            if tr_params:
                param_tr_instances.setdefault(tname, []).append(inst_name)
            if inst_name in seen_inst_names or (tr_params and (inst_name in seen_tr_names or inst_name in decl_by_domain)):
                raise _spec_err(f"expanded transition name {inst_name!r} collides", ln, fn)
            seen_inst_names.add(inst_name)

            guard_parts: list[BoolExpr] = []
            if src != "*":
                guard_parts.append(StateEq(src, positive=True))
            eff_parts: list[BoolExpr] = []
            mod_xry: set[str] = set()
            if dst != "*":
                eff_parts.append(StateEq(dst, positive=True, is_next=True))
                mod_xry.add(decl_by_domain["state"].xry_name)

            rec_slots = _compile_clauses(
                f"transition {inst_name}",
                clauses,
                container_ops,
                apply_calls,
                bound,
                allow_actor=bool(users),
                allow_records=bool(users),
                guard_parts=guard_parts,
                eff_parts=eff_parts,
                mod_xry=mod_xry,
                ln=ln,
                fn=fn,
            )
            raw_guard = BAnd(tuple(guard_parts)) if guard_parts else BConst(True)
            parsed_transitions.append(
                (ln, fn, tname, inst_name, src, dst, tuple(tr_roles), raw_guard, eff_parts, mod_xry, tuple(rec_slots))
            )

    for ln, fn, body in raw_items["action"]:
        if ":" not in body:
            raise _spec_err(f"`{schema.keywords['action']}` needs `<name>: <guard> => <effect>`", ln, fn)
        aname_raw, rest_a = body.split(":", 1)
        aname, act_params = _parse_tr_params(aname_raw, schema.keywords["action"], ln, fn)
        if not _IDENT_RE.fullmatch(aname):
            raise _spec_err(f"invalid action name {aname!r}", ln, fn)
        _reject_double_underscore(aname, "action name", ln, fn)
        if (
            aname in seen_tr_names
            or aname in seen_inst_names
            or aname in decl_by_domain
            or aname in user_set
            or aname in role_set
            or aname in pools
            or aname in queues
            or aname in bags
        ):
            raise _spec_err(f"action name {aname!r} is already used", ln, fn)
        seen_tr_names.add(aname)

        combos = list(itertools.product(*(range(pools[pn].size) for _vn, pn in act_params))) if act_params else [()]
        if len(raw_actions) + len(combos) > schema.limits["max_transitions"]:
            raise _spec_err(
                f"too many transitions/actions (>{schema.limits['max_transitions']})",
                ln,
                fn,
            )

        has_arrow = "=>" in rest_a
        if not has_arrow:
            if not rest_a.strip():
                raise _spec_err(f"`{schema.keywords['action']}` needs `<name>: <guard> => <effect>`", ln, fn)
            clauses_a, container_ops_a, apply_calls_a = _parse_transition_clauses(
                rest_a.strip(),
                ln,
                fn,
                container_kws=active_container_kws,
                havoc_kw=schema.keywords.get("havoc"),
                apply_kw=schema.keywords.get("apply"),
            )
            if not clauses_a and not container_ops_a and not apply_calls_a:
                raise _spec_err(f"`{schema.keywords['action']}` needs `<name>: <guard> => <effect>`", ln, fn)

        for combo in combos:
            bound = {vn: (pn, idx) for (vn, pn), idx in zip(act_params, combo)}
            inst_name = aname if not act_params else f"{aname}__{'__'.join(str(idx) for idx in combo)}"
            if act_params:
                param_tr_instances.setdefault(aname, []).append(inst_name)
            if inst_name in seen_inst_names or (act_params and (inst_name in seen_tr_names or inst_name in decl_by_domain)):
                raise _spec_err(f"expanded action name {inst_name!r} collides", ln, fn)
            seen_inst_names.add(inst_name)
            if has_arrow:
                guard_s, eff_s = rest_a.split("=>", 1)
                guard_ast, _ = _parse_expr(guard_s.strip(), ln, fn, f"action {inst_name} guard", bound_vars=bound)
                eff_ast, mod_xry = _parse_expr(
                    eff_s.strip(), ln, fn, f"action {inst_name} effect", allow_next=True, bound_vars=bound
                )
            else:
                g_parts: list[BoolExpr] = []
                e_parts: list[BoolExpr] = []
                m_xry: set[str] = set()
                _compile_clauses(
                    f"action {inst_name}",
                    clauses_a,
                    container_ops_a,
                    apply_calls_a,
                    bound,
                    allow_actor=False,
                    allow_records=False,
                    guard_parts=g_parts,
                    eff_parts=e_parts,
                    mod_xry=m_xry,
                    ln=ln,
                    fn=fn,
                )
                guard_ast = BAnd(tuple(g_parts)) if g_parts else BConst(True)
                eff_ast = BAnd(tuple(e_parts)) if e_parts else BConst(True)
                mod_xry = m_xry
            raw_actions.append((aname, ActionDef(f"act_{inst_name}", inst_name, guard_ast, eff_ast, tuple(sorted(mod_xry)))))

    # Parse `deny` directives
    denied_role_tr: set[tuple[str, str]] = set()
    denied_user_tr: set[tuple[str, str]] = set()
    for ln, fn, body in raw_items["deny"]:
        toks = body.split()
        if len(toks) != 2:
            raise _spec_err(f"`{schema.keywords['deny']}` needs `<role|user> <transition>`", ln, fn)
        who, tname = toks
        if tname not in seen_tr_names:
            raise _spec_err(f"`deny`: unknown transition {tname!r}" + _did_you_mean(tname, seen_tr_names), ln, fn)
        if who in user_set:
            denied_user_tr.add((who, tname))
        elif who in role_set:
            denied_role_tr.add((who, tname))
        else:
            raise _spec_err(
                f"`deny`: unknown role/user {who!r}" + _did_you_mean(who, set(roles) | set(users)), ln, fn
            )

    # Expand transitions into concrete ActionDefs and TransitionMeta
    actions: list[ActionDef] = []
    transition_meta: dict[str, TransitionMeta] = {}
    parent_action_lists: dict[str, list[str]] = {}
    parent_roles: dict[str, tuple[str, ...]] = {}

    for _ln, _fn, tname, inst_name, _src, _dst, tr_roles, raw_guard, eff_parts, mod_xry, rec_slots in parsed_transitions:
        parent_roles[tname] = tr_roles
        if users:
            elig_users: list[str] = []
            tr_role_set = set(tr_roles)
            for u, uroles in users.items():
                if not any(r in tr_role_set for r in uroles):
                    continue
                if any((r, tname) in denied_role_tr for r in uroles) or (u, tname) in denied_user_tr:
                    continue
                elig_users.append(u)
            if not elig_users:
                xname = f"act_{inst_name}"
                actions.append(ActionDef(xname, inst_name, BConst(False), BConst(True), ()))
                transition_meta[inst_name] = TransitionMeta(inst_name, tr_roles, BConst(False), ())
                parent_action_lists.setdefault(tname, [])
            else:
                act_names: list[str] = []
                for u in elig_users:
                    xname = f"act_{len(inst_name)}_{inst_name}__{u}"
                    u_guard = _substitute_actor_in_expr(raw_guard, u)
                    u_eff_parts = list(eff_parts)
                    for slot in rec_slots:
                        u_eff_parts.append(RecEqUser(slot, u, positive=True, is_next=True))
                    u_eff = BAnd(tuple(u_eff_parts)) if u_eff_parts else BConst(True)
                    actions.append(ActionDef(xname, f"{inst_name} by {u}", u_guard, u_eff, tuple(sorted(mod_xry))))
                    act_names.append(xname)
                transition_meta[inst_name] = TransitionMeta(inst_name, tr_roles, raw_guard, tuple(act_names))
                parent_action_lists.setdefault(tname, []).extend(act_names)
        else:
            disabled = any((r, tname) in denied_role_tr for r in tr_roles)
            xname = f"act_{inst_name}"
            guard_fin = BConst(False) if disabled else raw_guard
            eff_fin = BAnd(tuple(eff_parts)) if eff_parts else BConst(True)
            actions.append(ActionDef(xname, inst_name, guard_fin, eff_fin, tuple(sorted(mod_xry))))
            act_tup = (xname,) if not disabled else ()
            transition_meta[inst_name] = TransitionMeta(inst_name, tr_roles, guard_fin, act_tup)
            parent_action_lists.setdefault(tname, []).extend(act_tup)

    for parent_name, ra in raw_actions:
        actions.append(ra)
        transition_meta[ra.label] = TransitionMeta(ra.label, (), ra.guard, (ra.xry_name,))
        parent_action_lists.setdefault(parent_name, []).append(ra.xry_name)

    for pname, act_list in parent_action_lists.items():
        if pname not in transition_meta:
            transition_meta[pname] = TransitionMeta(pname, parent_roles.get(pname, ()), BConst(True), tuple(act_list))

    if len(actions) > schema.limits["max_transitions"]:
        raise _spec_err(
            f"too many transitions/actions ({len(actions)} > max_transitions={schema.limits['max_transitions']})",
            None,
            source_name,
        )

    if schema.features["stutter"]:
        stut_name = "act___stutter"
        while any(a.xry_name == stut_name for a in actions):
            stut_name += "_"
        actions.append(ActionDef(stut_name, "idle", BConst(True), BConst(True), (), is_stutter=True))

    # Raw trans (only when raw_trans feature enabled)
    raw_trans: list[BoolExpr] = []
    for ln, fn, body in raw_items["trans"]:
        e_ast, _ = _parse_expr(body, ln, fn, schema.keywords["trans"], allow_next=True)
        raw_trans.append(e_ast)

    # Properties & defaults
    forbids: list[BoolExpr] = []
    eventuallies: list[BoolExpr] = []
    always_eventuallies: list[tuple[BoolExpr, BoolExpr]] = []
    used_macros: list[str] = []
    skipped_macro_kind = False

    if mode in ("bmc", "induction"):
        for e_str in schema.defaults_forbids:
            e_ast, _ = _parse_expr(_alpha_rename_template(e_str, _alloc_fresh_bv), None, str(schema.path), "defaults.forbids")
            forbids.append(e_ast)
    for ln, fn, body in raw_items["forbid"]:
        e_ast, _ = _parse_expr(body, ln, fn, schema.keywords["forbid"])
        forbids.append(e_ast)
    for ln, fn, body in raw_items["eventually"]:
        e_ast, _ = _parse_expr(body, ln, fn, schema.keywords["eventually"])
        eventuallies.append(e_ast)
    for ln, fn, body in raw_items["always_eventually"]:
        sp = _split_top_level_arrow(body)
        if sp is None:
            raise _spec_err(f"`{schema.keywords['always_eventually']}` needs `<trig> -> <goal>`", ln, fn)
        tr_ast, _ = _parse_expr(sp[0], ln, fn, schema.keywords["always_eventually"])
        gl_ast, _ = _parse_expr(sp[1], ln, fn, schema.keywords["always_eventually"])
        always_eventuallies.append((tr_ast, gl_ast))

    # Property macro calls
    for ln, fn, mname, rest in macro_calls:
        macro = schema.properties[mname]
        body_main = rest
        when_str = "true"
        if macro.optional_when:
            body_main, when_str = _strip_optional_when(rest)

        raw_args: list[str]
        if macro.kind == "always_eventually" and len(macro.params) == 2:
            arrow = _split_top_level_arrow(body_main)
            if arrow is not None:
                raw_args = [arrow[0], arrow[1]]
            elif macro.params[0].kind == "expr" or macro.params[1].kind == "expr":
                raise _spec_err(f"`{mname}` needs `<trig> -> <goal>`", ln, fn)
            else:
                raw_args = body_main.split()
        elif len(macro.params) == 1 and macro.params[0].kind == "expr":
            raw_args = [body_main.strip()]
        else:
            raw_args = body_main.replace(",", " ").split()

        if len(raw_args) != len(macro.params):
            expected = " ".join(f"<{p.name}>" for p in macro.params)
            raise _spec_err(f"`{mname}` expects arguments `{expected}`", ln, fn)

        subs = _validate_macro_args(
            mname,
            macro.params,
            macro.distinct_params,
            raw_args,
            decl_by_domain=decl_by_domain,
            states=state_set,
            roles=role_set,
            users=user_set,
            records=rec_set,
            pools=pools,
            queues=queues,
            bags=bags,
            bound_vars={},
            parse_expr_fn=lambda e_s, w_s: _parse_expr(e_s, ln, fn, w_s),
            allow_slot_refs=False,
            ln=ln,
            fn=fn,
        )

        if macro.optional_when:
            _parse_expr(when_str, ln, fn, f"{mname} when")
            subs["when"] = f"({when_str})"

        def _expand(tmpl: str) -> BoolExpr:
            alpha_t = _alpha_rename_template(tmpl, _alloc_fresh_bv)
            expanded = re.sub(r"\{([^{}]+)\}", lambda m: subs[m.group(1)], alpha_t)
            ast, _ = _parse_expr(expanded, ln, fn, mname)
            return ast

        if mname not in used_macros:
            used_macros.append(mname)
        ev_expr = _expand(macro.expr) if macro.kind in ("forbid", "eventually", "assume", "init") else None
        ae_pair = (_expand(macro.trigger), _expand(macro.goal)) if macro.kind == "always_eventually" else None
        if mname in disabled_macros:
            skipped_macro_kind = True
            continue
        if macro.kind == "forbid":
            assert ev_expr is not None
            forbids.append(ev_expr)
        elif macro.kind == "eventually":
            assert ev_expr is not None
            eventuallies.append(ev_expr)
        elif macro.kind == "assume":
            assert ev_expr is not None
            assumes.append(ev_expr)
        elif macro.kind == "init":
            assert ev_expr is not None
            inits.append(ev_expr)
        else:
            assert ae_pair is not None
            always_eventuallies.append(ae_pair)

    if disabled_macros and skipped_macro_kind:
        if mode in ("bmc", "induction") and not forbids:
            forbids.append(BConst(False))
        elif mode in ("ltl", "ltl_complete") and not (eventuallies or always_eventuallies):
            eventuallies.append(BConst(True))

    # Validate mode vs property constraints matching `.xry` rules
    if mode in ("bmc", "induction"):
        if eventuallies or always_eventuallies:
            raise _spec_err(f"liveness properties require `mode ltl` or `mode ltl_complete` (mode is {mode})", None, source_name)
        for fk in ("fair", "weak_fair", "strong_fair"):
            if raw_items[fk]:
                raise _spec_err(
                    f"`{schema.keywords[fk]}` requires `mode ltl` or `mode ltl_complete` (mode is {mode})",
                    raw_items[fk][0][0],
                    raw_items[fk][0][1],
                )
        if not forbids:
            raise _spec_err(f"`mode {mode}` requires at least one safety property; nothing to verify", None, source_name)
    else:
        if forbids:
            raise _spec_err("safety `forbid` properties require `mode bmc` or `mode induction`", None, source_name)
        if not (eventuallies or always_eventuallies):
            raise _spec_err(f"`mode {mode}` requires at least one liveness property (`eventually` / `always_eventually`)", None, source_name)

    # Parse fairness (`fair`, `weak_fair`, `strong_fair`, `[defaults].fair`, `default_fairness`).
    # Keep `fairs`, `weak_fairs`, `strong_fairs` separated in exact order so Path A (`emit_xry`) and
    # Path B (`build_semantics`) align 1-to-1 with `bmc_compiler.py`'s justice/compassion ordering.
    fairs: list[FairAction | FairExpr] = []
    weak_fairs: list[FairAction | FairImp] = []
    strong_fairs: list[FairAction | FairImp] = []
    action_xry_set = {a.xry_name for a in actions}

    def _resolve_fair_actions(arg: str, ln: int | None, fn: str | None) -> tuple[str, ...] | None:
        """If `arg` is `<transition>`, `<transition>@<user>`, or an xry action name, return matching
        `.xry` action names (empty tuple if defined transition has 0 eligible actions), else None."""
        if "@" in arg:
            tn, un = arg.split("@", 1)
            if tn in param_tr_instances:
                insts = param_tr_instances[tn]
                valid_for_user = [inst for inst in insts if f"act_{len(inst)}_{inst}__{un}" in action_xry_set]
                if not users:
                    raise _spec_err(
                        f"parameterized action/transition {tn!r} does not support `@{un}` without `{schema.keywords['user']}`; "
                        f"use `{tn}` for all instances or `{insts[0]}`",
                        ln,
                        fn,
                    )
                example = (
                    f"{valid_for_user[0]}@{un}"
                    if valid_for_user
                    else (f"{insts[0]}@{un}" if un in user_set else f"{insts[0]}@<user>")
                )
                raise _spec_err(
                    f"parameterized transition {tn!r} cannot use `{tn}@{un}`; "
                    f"use `{tn}` for all instances/users or a concrete expanded instance like `{example}`",
                    ln,
                    fn,
                )
            if tn not in transition_meta:
                raise _spec_err(f"unknown transition {tn!r}" + _did_you_mean(tn, transition_meta), ln, fn)
            if un not in user_set:
                raise _spec_err(f"unknown user {un!r}" + _did_you_mean(un, users), ln, fn)
            xname = f"act_{len(tn)}_{tn}__{un}"
            if xname not in action_xry_set:
                raise _spec_err(f"transition {tn!r} is not executable by {un!r}", ln, fn)
            return (xname,)
        if arg in transition_meta:
            return transition_meta[arg].action_names
        if arg in action_xry_set:
            return (arg,)
        return None

    def _add_fair_named(target_list: list, act_names: tuple[str, ...], kind: str) -> None:
        if not act_names:
            if kind == "fair":
                target_list.append(FairExpr(BConst(False)))
            else:
                target_list.append(FairImp(BConst(False), BConst(False)))
            return
        for an in act_names:
            target_list.append(FairAction(an))

    if mode in ("ltl", "ltl_complete"):
        for fstr in schema.defaults_fair:
            act_names = _resolve_fair_actions(fstr, None, str(schema.path))
            if act_names is not None:
                _add_fair_named(fairs, act_names, "fair")
            else:
                e_ast, _ = _parse_expr(
                    _alpha_rename_template(fstr, _alloc_fresh_bv), None, str(schema.path), "defaults.fair", allow_next=True
                )
                fairs.append(FairExpr(e_ast))

    for ln, fn, body in raw_items["fair"]:
        act_names = _resolve_fair_actions(body, ln, fn)
        if act_names is not None:
            _add_fair_named(fairs, act_names, "fair")
        else:
            e_ast, _ = _parse_expr(body, ln, fn, schema.keywords["fair"], allow_next=True)
            fairs.append(FairExpr(e_ast))

    for ln, fn, body in raw_items["weak_fair"]:
        act_names = _resolve_fair_actions(body, ln, fn)
        if act_names is not None:
            _add_fair_named(weak_fairs, act_names, "weak_fair")
        else:
            sp = _split_top_level_arrow(body)
            if sp is None:
                if _IDENT_RE.fullmatch(body) and body not in decl_by_domain and body not in _RESERVED_BASE:
                    raise _spec_err(
                        f"unknown transition/action {body!r} in `{schema.keywords['weak_fair']}`"
                        + _did_you_mean(body, transition_meta),
                        ln,
                        fn,
                    )
                raise _spec_err(
                    f"`{schema.keywords['weak_fair']}` expects a transition name or `<enabled> -> <taken>`", ln, fn
                )
            en_ast, _ = _parse_expr(sp[0], ln, fn, schema.keywords["weak_fair"], allow_next=True)
            tk_ast, _ = _parse_expr(sp[1], ln, fn, schema.keywords["weak_fair"], allow_next=True)
            weak_fairs.append(FairImp(en_ast, tk_ast))

    for ln, fn, body in raw_items["strong_fair"]:
        act_names = _resolve_fair_actions(body, ln, fn)
        if act_names is not None:
            _add_fair_named(strong_fairs, act_names, "strong_fair")
        else:
            sp = _split_top_level_arrow(body)
            if sp is None:
                if _IDENT_RE.fullmatch(body) and body not in decl_by_domain and body not in _RESERVED_BASE:
                    raise _spec_err(
                        f"unknown transition/action {body!r} in `{schema.keywords['strong_fair']}`"
                        + _did_you_mean(body, transition_meta),
                        ln,
                        fn,
                    )
                raise _spec_err(
                    f"`{schema.keywords['strong_fair']}` expects a transition name or `<enabled> -> <taken>`", ln, fn
                )
            en_ast, _ = _parse_expr(sp[0], ln, fn, schema.keywords["strong_fair"], allow_next=True)
            tk_ast, _ = _parse_expr(sp[1], ln, fn, schema.keywords["strong_fair"], allow_next=True)
            strong_fairs.append(FairImp(en_ast, tk_ast))

    if mode in ("ltl", "ltl_complete") and schema.features["default_fairness"] in ("weak", "strong"):
        df = schema.features["default_fairness"]
        for act in actions:
            if act.is_stutter:
                continue
            if df == "weak":
                weak_fairs.append(FairAction(act.xry_name))
            else:
                strong_fairs.append(FairAction(act.xry_name))

    return DeclarativeSpec(
        schema=schema,
        mode=mode,
        steps=steps,
        decls=tuple(decls),
        decl_by_domain=decl_by_domain,
        states=tuple(states),
        initial_state=initial_state,
        roles=tuple(roles),
        users=users,
        records=tuple(records),
        inits=tuple(inits),
        assumes=tuple(assumes),
        raw_trans=tuple(raw_trans),
        actions=tuple(actions),
        forbids=tuple(forbids),
        eventuallies=tuple(eventuallies),
        always_eventuallies=tuple(always_eventuallies),
        fairs=tuple(fairs),
        weak_fairs=tuple(weak_fairs),
        strong_fairs=tuple(strong_fairs),
        used_macros=tuple(used_macros),
        used_expr_macros=tuple(used_expr_macros),
        used_effect_macros=tuple(used_effect_macros),
    )


# ------------------------------------------------------------------ Path A: .xry Emitter
def _int_to_xry(e: IntExpr, decl_by_domain: dict[str, VarDecl]) -> str:
    if isinstance(e, IConst):
        return str(e.value)
    if isinstance(e, IVar):
        d = decl_by_domain[e.name]
        return f"next.{d.xry_name}" if e.is_next else d.xry_name
    if isinstance(e, INeg):
        return f"-({_int_to_xry(e.sub, decl_by_domain)})"
    if isinstance(e, IBin):
        return f"({_int_to_xry(e.lhs, decl_by_domain)} {e.op} {_int_to_xry(e.rhs, decl_by_domain)})"
    raise TypeError(f"unexpected IntExpr {e!r}")


def _expr_to_xry(e: BoolExpr, spec: DeclarativeSpec) -> str:
    decls = spec.decl_by_domain
    if isinstance(e, BConst):
        return "true" if e.value else "false"
    if isinstance(e, StateEq):
        ref = f"{'next.' if e.is_next else ''}{decls['state'].xry_name}"
        op = "==" if e.positive else "!="
        return f"{ref}{op}st_{e.state}"
    if isinstance(e, BoolRef):
        ref = f"{'next.' if e.is_next else ''}{decls[e.name].xry_name}"
        return ref if e.positive else f"not {ref}"
    if isinstance(e, EnumEq):
        ref = f"{'next.' if e.is_next else ''}{decls[e.var].xry_name}"
        op = "==" if e.positive else "!="
        return f"{ref}{op}ev_{e.value}"
    if isinstance(e, EnumEqEnum):
        d1 = decls[e.var1]
        d2 = decls[e.var2]
        r1 = f"{'next.' if e.is_next1 else ''}{d1.xry_name}"
        r2 = f"{'next.' if e.is_next2 else ''}{d2.xry_name}"
        terms = [f"({r1}=={xv} and {r2}=={xv})" for xv in d1.xry_values]
        joined = "(" + " or ".join(terms) + ")"
        return joined if e.positive else f"(not {joined})"
    if isinstance(e, RecEqUser):
        ref = f"{'next.' if e.is_next else ''}{decls[e.slot].xry_name}"
        op = "==" if e.positive else "!="
        return f"{ref}{op}u_{e.user}"
    if isinstance(e, RecEqRec):
        d1 = decls[e.slot1]
        d2 = decls[e.slot2]
        r1 = f"{'next.' if e.is_next1 else ''}{d1.xry_name}"
        r2 = f"{'next.' if e.is_next2 else ''}{d2.xry_name}"
        terms = [f"({r1}=={xv} and {r2}=={xv})" for xv in d1.xry_values]
        joined = "(" + " or ".join(terms) + ")"
        return joined if e.positive else f"(not {joined})"
    if isinstance(e, RecHasRole):
        d = decls[e.slot]
        ref = f"{'next.' if e.is_next else ''}{d.xry_name}"
        holders = [f"{ref}==u_{u}" for u in spec.users if e.role in spec.users[u]]
        if not holders:
            return "false" if e.positive else "true"
        joined = "(" + " or ".join(holders) + ")"
        return joined if e.positive else f"(not {joined})"
    if isinstance(e, IntCmp):
        return f"({_int_to_xry(e.lhs, decls)} {e.op} {_int_to_xry(e.rhs, decls)})"
    if isinstance(e, UnchangedExpr):
        xnames = ", ".join(decls[n].xry_name for n in e.names)
        return f"unchanged({xnames})"
    if isinstance(e, BNot):
        return f"(not {_expr_to_xry(e.sub, spec)})"
    if isinstance(e, BAnd):
        if not e.items:
            return "true"
        return "(" + " and ".join(_expr_to_xry(x, spec) for x in e.items) + ")"
    if isinstance(e, BOr):
        if not e.items:
            return "false"
        return "(" + " or ".join(_expr_to_xry(x, spec) for x in e.items) + ")"
    if isinstance(e, BImp):
        return f"({_expr_to_xry(e.lhs, spec)} -> {_expr_to_xry(e.rhs, spec)})"
    if isinstance(e, BIff):
        return f"({_expr_to_xry(e.lhs, spec)} <-> {_expr_to_xry(e.rhs, spec)})"
    raise TypeError(f"unexpected BoolExpr {e!r}")


def emit_xry(spec: DeclarativeSpec) -> str:
    """Lower a DeclarativeSpec independently to `.xry` IR (Path A)."""
    lines: list[str] = [f"mode {spec.mode}", f"steps {spec.steps}"]
    for d in spec.decls:
        if d.kind in ("flag", "var"):
            lines.append(f"var {d.xry_name}")
        elif d.kind in ("counter", "int"):
            lines.append(f"int {d.xry_name} {d.values[0]}..{d.values[-1]}")
        else:
            lines.append(f"enum {d.xry_name} = " + " | ".join(d.xry_values))

    for e in spec.inits:
        lines.append(f"init {_expr_to_xry(e, spec)}")
    for e in spec.assumes:
        lines.append(f"rule {_expr_to_xry(e, spec)}")
    for e in spec.raw_trans:
        lines.append(f"trans {_expr_to_xry(e, spec)}")

    if spec.actions:
        for act in spec.actions:
            g = _expr_to_xry(act.guard, spec)
            ef = _expr_to_xry(act.effect, spec)
            mod_set = set(act.modified)
            unframed_container = [
                d.xry_name
                for d in spec.decls
                if d.is_container_internal
                and d.xry_name not in mod_set
                and re.search(rf"\bnext\.{re.escape(d.xry_name)}\b", ef)
            ]
            if unframed_container:
                ef = f"({ef} and unchanged({', '.join(unframed_container)}))"
            havoc_tauts: list[str] = []
            for d in spec.decls:
                if d.is_container_internal or d.xry_name not in mod_set:
                    continue
                if re.search(rf"\bnext\.{re.escape(d.xry_name)}\b", ef):
                    continue
                if re.search(rf"\bunchanged\([^)]*\b{re.escape(d.xry_name)}\b", ef):
                    continue
                if d.kind in ("flag", "var"):
                    havoc_tauts.append(f"(next.{d.xry_name} or not next.{d.xry_name})")
                elif d.kind in ("counter", "int"):
                    lo = d.values[0]
                    havoc_tauts.append(f"(next.{d.xry_name} == {lo} or next.{d.xry_name} != {lo})")
                else:
                    xv0 = d.xry_values[0]
                    havoc_tauts.append(f"(next.{d.xry_name}=={xv0} or next.{d.xry_name}!={xv0})")
            if havoc_tauts:
                taut_str = " and ".join(havoc_tauts)
                ef = taut_str if ef == "true" else f"({ef} and {taut_str})"
            lines.append(f"action {act.xry_name}: {g} => {ef}")
    elif not spec.raw_trans:
        lines.append("trans false")

    for e in spec.forbids:
        lines.append(f"forbid {_expr_to_xry(e, spec)}")
    for e in spec.eventuallies:
        lines.append(f"eventually {_expr_to_xry(e, spec)}")
    for tr, gl in spec.always_eventuallies:
        lines.append(f"always_eventually {_expr_to_xry(tr, spec)} -> {_expr_to_xry(gl, spec)}")
    for f in spec.fairs:
        if isinstance(f, FairAction):
            lines.append(f"fair {f.action_name}")
        else:
            lines.append(f"fair {_expr_to_xry(f.expr, spec)}")
    for wf in spec.weak_fairs:
        if isinstance(wf, FairAction):
            lines.append(f"weak_fair {wf.action_name}")
        else:
            lines.append(f"weak_fair {_expr_to_xry(wf.enabled, spec)} -> {_expr_to_xry(wf.taken, spec)}")
    for sf in spec.strong_fairs:
        if isinstance(sf, FairAction):
            lines.append(f"strong_fair {sf.action_name}")
        else:
            lines.append(f"strong_fair {_expr_to_xry(sf.enabled, spec)} -> {_expr_to_xry(sf.taken, spec)}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ Path B: BSemantics Builder
def _b_not(e: Any) -> Any:
    if isinstance(e, bool):
        return not e
    return ["not", e]


def _b_and(items: list[Any]) -> Any:
    flat: list[Any] = []
    for x in items:
        if x is False:
            return False
        if x is True:
            continue
        if isinstance(x, list) and x and x[0] == "and":
            flat.extend(x[1:])
        else:
            flat.append(x)
    if not flat:
        return True
    return flat[0] if len(flat) == 1 else ["and", *flat]


def _b_or(items: list[Any]) -> Any:
    flat: list[Any] = []
    for x in items:
        if x is True:
            return True
        if x is False:
            continue
        if isinstance(x, list) and x and x[0] == "or":
            flat.extend(x[1:])
        else:
            flat.append(x)
    if not flat:
        return False
    return flat[0] if len(flat) == 1 else ["or", *flat]


def _collect_int_vars_domain(e: IntExpr, out: list[tuple[bool, str]]) -> None:
    if isinstance(e, IVar):
        key = (e.is_next, e.name)
        if key not in out:
            out.append(key)
    elif isinstance(e, INeg):
        _collect_int_vars_domain(e.sub, out)
    elif isinstance(e, IBin):
        _collect_int_vars_domain(e.lhs, out)
        _collect_int_vars_domain(e.rhs, out)


def _eval_int_domain(e: IntExpr, env: dict[tuple[bool, str], int]) -> int:
    if isinstance(e, IConst):
        return e.value
    if isinstance(e, IVar):
        return env[(e.is_next, e.name)]
    if isinstance(e, INeg):
        return -_eval_int_domain(e.sub, env)
    if isinstance(e, IBin):
        lv = _eval_int_domain(e.lhs, env)
        rv = _eval_int_domain(e.rhs, env)
        return lv + rv if e.op == "+" else lv - rv
    raise TypeError(f"unexpected IntExpr {e!r}")


def _cmp_int_domain(op: str, a: int, b: int) -> bool:
    if op == "==":
        return a == b
    if op == "!=":
        return a != b
    if op == "<":
        return a < b
    if op == "<=":
        return a <= b
    if op == ">":
        return a > b
    if op == ">=":
        return a >= b
    raise ValueError(f"unknown int cmp {op!r}")


def _lower_int_cmp_to_b(e: IntCmp, spec: DeclarativeSpec) -> Any:
    vars_used: list[tuple[bool, str]] = []
    _collect_int_vars_domain(e.lhs, vars_used)
    _collect_int_vars_domain(e.rhs, vars_used)
    if not vars_used:
        return _cmp_int_domain(e.op, _eval_int_domain(e.lhs, {}), _eval_int_domain(e.rhs, {}))

    product = 1
    ranges: list[tuple[int, ...]] = []
    for _is_nxt, vname in vars_used:
        vals = spec.decl_by_domain[vname].values
        ranges.append(vals)
        product *= len(vals)
        if product > bc.MAX_INT_CMP_PRODUCT:
            raise bc.XrySpecError(
                f"integer comparison covers {product} combinations (> MAX_INT_CMP_PRODUCT={bc.MAX_INT_CMP_PRODUCT})"
            )

    # Enumerate satisfying combinations as a DNF (matches exact no-wrap bounded int semantics).
    sat_conj: list[Any] = []

    def enum_combos(idx: int, env: dict[tuple[bool, str], int], atoms: list[Any]) -> None:
        if idx == len(vars_used):
            if _cmp_int_domain(e.op, _eval_int_domain(e.lhs, env), _eval_int_domain(e.rhs, env)):
                sat_conj.append(_b_and(list(atoms)))
            return
        is_nxt, vname = vars_used[idx]
        layer = "next" if is_nxt else "cur"
        xname = spec.decl_by_domain[vname].xry_name
        for val in ranges[idx]:
            env[(is_nxt, vname)] = val
            atoms.append([layer, xname, val])
            enum_combos(idx + 1, env, atoms)
            atoms.pop()
            del env[(is_nxt, vname)]

    enum_combos(0, {}, [])
    return _b_or(sat_conj)


def _unchanged_var_b(d: VarDecl) -> Any:
    if d.kind in ("flag", "var"):
        return _b_or([
            _b_and([["cur", d.xry_name, True], ["next", d.xry_name, True]]),
            _b_and([["cur", d.xry_name, False], ["next", d.xry_name, False]]),
        ])
    return _b_or([
        _b_and([["cur", d.xry_name, xv], ["next", d.xry_name, xv]])
        for xv in d.xry_values
    ])


def _expr_to_b(e: BoolExpr, spec: DeclarativeSpec) -> Any:
    decls = spec.decl_by_domain
    if isinstance(e, BConst):
        return e.value
    if isinstance(e, StateEq):
        layer = "next" if e.is_next else "cur"
        atom = [layer, decls["state"].xry_name, f"st_{e.state}"]
        return atom if e.positive else _b_not(atom)
    if isinstance(e, BoolRef):
        layer = "next" if e.is_next else "cur"
        return [layer, decls[e.name].xry_name, e.positive]
    if isinstance(e, EnumEq):
        layer = "next" if e.is_next else "cur"
        atom = [layer, decls[e.var].xry_name, f"ev_{e.value}"]
        return atom if e.positive else _b_not(atom)
    if isinstance(e, EnumEqEnum):
        d1 = decls[e.var1]
        d2 = decls[e.var2]
        l1 = "next" if e.is_next1 else "cur"
        l2 = "next" if e.is_next2 else "cur"
        disj = _b_or([_b_and([[l1, d1.xry_name, xv], [l2, d2.xry_name, xv]]) for xv in d1.xry_values])
        return disj if e.positive else _b_not(disj)
    if isinstance(e, RecEqUser):
        layer = "next" if e.is_next else "cur"
        atom = [layer, decls[e.slot].xry_name, f"u_{e.user}"]
        return atom if e.positive else _b_not(atom)
    if isinstance(e, RecEqRec):
        d1 = decls[e.slot1]
        d2 = decls[e.slot2]
        l1 = "next" if e.is_next1 else "cur"
        l2 = "next" if e.is_next2 else "cur"
        disj = _b_or([_b_and([[l1, d1.xry_name, xv], [l2, d2.xry_name, xv]]) for xv in d1.xry_values])
        return disj if e.positive else _b_not(disj)
    if isinstance(e, RecHasRole):
        d = decls[e.slot]
        layer = "next" if e.is_next else "cur"
        holders = [[layer, d.xry_name, f"u_{u}"] for u in spec.users if e.role in spec.users[u]]
        disj = _b_or(holders)
        return disj if e.positive else _b_not(disj)
    if isinstance(e, IntCmp):
        return _lower_int_cmp_to_b(e, spec)
    if isinstance(e, UnchangedExpr):
        return _b_and([_unchanged_var_b(decls[n]) for n in e.names])
    if isinstance(e, BNot):
        return _b_not(_expr_to_b(e.sub, spec))
    if isinstance(e, BAnd):
        return _b_and([_expr_to_b(x, spec) for x in e.items])
    if isinstance(e, BOr):
        return _b_or([_expr_to_b(x, spec) for x in e.items])
    if isinstance(e, BImp):
        return _b_or([_b_not(_expr_to_b(e.lhs, spec)), _expr_to_b(e.rhs, spec)])
    if isinstance(e, BIff):
        lb = _expr_to_b(e.lhs, spec)
        rb = _expr_to_b(e.rhs, spec)
        return _b_or([_b_and([lb, rb]), _b_and([_b_not(lb), _b_not(rb)])])
    raise TypeError(f"unexpected BoolExpr {e!r}")


def build_semantics(spec: DeclarativeSpec) -> dict[str, Any]:
    """Independently lower a DeclarativeSpec into `domain_tv.BSemantics` JSON data (Path B)."""
    vars_json: list[dict[str, Any]] = []
    for d in spec.decls:
        if d.kind in ("flag", "var"):
            vars_json.append({"name": d.xry_name, "kind": "bool", "label": d.domain_name})
        elif d.kind in ("counter", "int"):
            vars_json.append({"name": d.xry_name, "kind": "int", "values": list(d.values), "label": d.domain_name})
        else:
            vars_json.append(
                {
                    "name": d.xry_name,
                    "kind": "enum",
                    "values": list(d.xry_values),
                    "label": d.domain_name,
                    "value_labels": list(d.values),
                }
            )

    init_b = _b_and([_expr_to_b(e, spec) for e in spec.inits])
    assume_b = _b_and([_expr_to_b(e, spec) for e in spec.assumes])
    trans_b = _b_and([_expr_to_b(e, spec) for e in spec.raw_trans])

    trs_json: list[dict[str, Any]] = []
    for act in spec.actions:
        mod_set = set(act.modified)
        frames = [_unchanged_var_b(d) for d in spec.decls if d.xry_name not in mod_set]
        rel = _b_and([trans_b, _expr_to_b(act.guard, spec), _expr_to_b(act.effect, spec), *frames])
        trs_json.append({"name": act.xry_name, "label": act.label, "rel": rel})

    out: dict[str, Any] = {
        "mode": spec.mode,
        "horizon": spec.steps,
        "vars": vars_json,
        "init": init_b,
        "assume": assume_b,
        "transitions": trs_json,
    }
    if spec.mode in ("bmc", "induction"):
        out["bad"] = _b_or([_expr_to_b(e, spec) for e in spec.forbids])
    else:
        act_map = {a.xry_name: a for a in spec.actions}
        justices_b: list[Any] = []
        for f in spec.fairs:
            if isinstance(f, FairAction):
                justices_b.append(["action", f.action_name])
            else:
                justices_b.append(_expr_to_b(f.expr, spec))
        for wf in spec.weak_fairs:
            if isinstance(wf, FairAction):
                guard_b = _expr_to_b(act_map[wf.action_name].guard, spec)
                justices_b.append(_b_or([_b_not(guard_b), ["action", wf.action_name]]))
            else:
                justices_b.append(_b_or([_b_not(_expr_to_b(wf.enabled, spec)), _expr_to_b(wf.taken, spec)]))
        compassions_b: list[list[Any]] = []
        for sf in spec.strong_fairs:
            if isinstance(sf, FairAction):
                guard_b = _expr_to_b(act_map[sf.action_name].guard, spec)
                compassions_b.append([guard_b, ["action", sf.action_name]])
            else:
                compassions_b.append([_expr_to_b(sf.enabled, spec), _expr_to_b(sf.taken, spec)])

        out["bad"] = False
        out["eventuallies"] = [_expr_to_b(e, spec) for e in spec.eventuallies]
        out["always_eventuallies"] = [[_expr_to_b(tr, spec), _expr_to_b(gl, spec)] for tr, gl in spec.always_eventuallies]
        out["justices"] = justices_b
        out["compassions"] = compassions_b
    return out


# ------------------------------------------------------------------ Verification Pipeline
def _cross_check_explicit(
    pipe_res: runner.VerifyResult,
    sem: domain_tv.BSemantics,
    final_steps: int,
    max_states: int,
    timeout_s: float,
) -> tuple[domain_tv.ExploreResult | None, str | None]:
    """Run budgeted explicit-state cross-check (`explore`, `explore_induction`, `explore_ltl`).
    Returns `(exp_res, mismatch_msg)` where `exp_res is None` means over budget."""
    import sys

    old_limit = sys.getrecursionlimit()
    if old_limit < 2000:
        sys.setrecursionlimit(2000)
    try:
        deadline = time.monotonic() + timeout_s if timeout_s > 0 else time.monotonic()
        if sem.mode == "bmc":
            exp = domain_tv.explore(sem, max_states=max_states, deadline=deadline)
        elif sem.mode == "induction":
            exp = domain_tv.explore_induction(sem, max_states=max_states, deadline=deadline)
        else:
            exp = domain_tv.explore_ltl(sem, max_states=max_states, deadline=deadline)
    except domain_tv.ExploreBudget:
        return None, None
    finally:
        if old_limit < 2000:
            sys.setrecursionlimit(old_limit)

    st = pipe_res.status
    pipe_depth = (len(pipe_res.trace) - 1) if pipe_res.trace else None

    if sem.mode == "bmc":
        if st == "VERIFIED" and exp.status == "VERIFIED":
            return exp, None
        if st == "VACUOUS" and exp.status == "VACUOUS":
            return exp, None
        if st == "VIOLATION" and exp.status == "VIOLATION":
            if pipe_depth != exp.depth:
                return exp, (
                    f"shallowest violation depth differs (pipeline=step {pipe_depth}, explicit explore=step {exp.depth})"
                )
            return exp, None
        return exp, f"declarative pipeline={st}, explicit explore={exp.status}"

    if sem.mode == "induction":
        if st == "VERIFIED" and exp.status == "VERIFIED":
            return exp, None
        if st == "VACUOUS" and exp.status == "VACUOUS":
            return exp, None
        if st == "VIOLATION" and exp.status == "VIOLATION":
            if pipe_depth != exp.depth:
                return exp, (
                    f"shallowest violation depth differs (pipeline=step {pipe_depth}, explicit explore=step {exp.depth})"
                )
            return exp, None
        if st == "INCONCLUSIVE":
            if exp.status == "VACUOUS":
                return exp, "declarative pipeline=INCONCLUSIVE, explicit explore=VACUOUS"
            if exp.status == "VIOLATION" and exp.depth is not None and exp.depth <= final_steps:
                return exp, (
                    f"k-induction reported INCONCLUSIVE at steps={final_steps} but explicit explore found "
                    f"VIOLATION at depth {exp.depth}"
                )
            return exp, None
        return exp, f"declarative pipeline={st}, explicit explore={exp.status}"

    # ltl / ltl_complete
    if st == "VACUOUS":
        if pipe_res.phase == "sanity":
            if exp.status != "VACUOUS":
                return exp, f"declarative pipeline=VACUOUS (init), explicit explore={exp.status}"
            return exp, None
        # fair_run vacuity checks exact lasso of length `steps`, whereas unbounded fair SCCs may have another period.
        return exp, None
    if st == "VIOLATION":
        if exp.status == "VIOLATION":
            return exp, None
        return exp, f"declarative pipeline=VIOLATION, explicit explore={exp.status}"
    if st == "INCONCLUSIVE":
        if exp.status == "VACUOUS":
            return exp, "declarative pipeline=INCONCLUSIVE, explicit explore=VACUOUS"
        return exp, None
    if st == "VERIFIED":
        if sem.mode == "ltl_complete" and exp.status != "VERIFIED":
            return exp, f"declarative pipeline=VERIFIED (complete LTL), explicit explore={exp.status}"
        if exp.status == "VACUOUS":
            return exp, "declarative pipeline=VERIFIED (bounded LTL), explicit explore=VACUOUS"
        return exp, None
    return exp, f"unexpected status {st}"


def _verify_one_declarative(
    schema: DeclarativeSchema,
    spec_text: str,
    *,
    base_dir: Path | None,
    source_name: str | None,
    emit_xry_path: Path | None,
    auto_steps: int | None,
    require_reference: bool,
    reference_timeout: float,
    max_states: int,
    disabled_macros: frozenset[str] = frozenset(),
    expr_macro_overrides: dict[str, bool] | None = None,
    disabled_effect_macros: frozenset[str] = frozenset(),
    meta_out: dict[str, Any] | None = None,
) -> runner.VerifyResult:
    import sys
    import domain_engine

    decl_spec = parse_declarative_spec(
        schema,
        spec_text,
        base_dir=base_dir,
        source_name=source_name,
        disabled_macros=disabled_macros,
        expr_macro_overrides=expr_macro_overrides,
        disabled_effect_macros=disabled_effect_macros,
    )
    if meta_out is not None:
        meta_out["used_macros"] = decl_spec.used_macros
        meta_out["used_expr_macros"] = decl_spec.used_expr_macros
        meta_out["used_effect_macros"] = decl_spec.used_effect_macros
    if auto_steps is not None:
        if auto_steps < 0:
            raise XiryuError("--auto-steps must be a non-negative integer")
        if decl_spec.mode not in ("ltl_complete", "induction"):
            raise XiryuError("--auto-steps is only supported for `mode induction` and `mode ltl_complete`")
        start_st = max(decl_spec.steps, 1 if decl_spec.mode == "ltl_complete" else 0)
        if auto_steps < start_st:
            raise XiryuError(f"--auto-steps ({auto_steps}) must be >= starting steps ({start_st})")

    xry_text = emit_xry(decl_spec)
    parsed_xry = bc.parse_spec(xry_text)
    sem_obj = build_semantics(decl_spec)
    sem_base = domain_tv.parse_semantics(sem_obj)

    tv = domain_tv.validate_translation(sem_base, parsed_xry)
    if tv.status == domain_tv.TV_FAIL:
        raise domain_engine.DomainMismatchError(
            f"DOMAIN MISMATCH: 1-step translation validation failed on {source_name or '<spec>'} "
            f"(declarative domain '{schema.name}'): {tv.reason}"
        )
    if tv.status != domain_tv.TV_PASS:
        raise XiryuError(f"translation validation did not complete on {source_name or '<spec>'}: {tv.reason}")

    if auto_steps is None:
        pipe_res = runner.verify_spec(parsed_xry)
        final_steps = decl_spec.steps
    else:
        start_st = max(decl_spec.steps, 1 if decl_spec.mode == "ltl_complete" else 0)
        pipe_res = None
        final_steps = start_st
        for cur in range(start_st, auto_steps + 1):
            final_steps = cur
            pipe_res = runner.verify_spec(replace(parsed_xry, steps=cur))
            if pipe_res.status == "VERIFIED" and decl_spec.mode == "induction":
                pipe_res = replace(pipe_res, detail=f"{pipe_res.detail} at steps={cur} (--auto-steps)")
            if (
                pipe_res.status == "INCONCLUSIVE"
                or (pipe_res.status == "VACUOUS" and pipe_res.phase == "fair_run")
            ) and cur < auto_steps:
                print(
                    f"[xiryu] steps={cur}: {pipe_res.status} ({pipe_res.phase}), trying steps={cur + 1}...",
                    file=sys.stderr,
                )
                continue
            break
        assert pipe_res is not None
        if final_steps != decl_spec.steps:
            # Keep `emit_xry_path` output consistent if user passed `--emit-xry`.
            decl_spec = replace(decl_spec, steps=final_steps)
            xry_text = emit_xry(decl_spec)

    if pipe_res.status == "REJECTED":
        return pipe_res

    sem_final = replace(sem_base, horizon=final_steps)
    if meta_out is not None:
        meta_out["decl_spec"] = decl_spec
        meta_out["sem_final"] = sem_final

    # Confirm any VIOLATION trace against Side B semantics; render INCONCLUSIVE witnesses in domain terms.
    witness: list[dict] | None = None
    witness_title: str | None = None
    if pipe_res.status == "VIOLATION":
        if pipe_res.trace is None:
            raise XiryuError(f"internal error: VIOLATION without trace on {source_name or '<spec>'}")
        try:
            if decl_spec.mode in ("ltl", "ltl_complete"):
                witness = domain_tv.replay_lasso(sem_final, pipe_res.trace, pipe_res.loop_start)
                witness_title = "Counterexample lasso (confirmed in domain terms):"
            else:
                witness = domain_tv.replay_trace(sem_final, pipe_res.trace)
                witness_title = "Counterexample (confirmed in domain terms):"
        except ValueError as e:
            raise XiryuError(f"failed to replay counterexample against domain semantics: {e}") from e
    elif pipe_res.status == "INCONCLUSIVE" and pipe_res.trace:
        witness = domain_tv.format_domain_trace(sem_final, pipe_res.trace, pipe_res.loop_start)
        witness_title = runner.COMPLETENESS_TITLE if pipe_res.phase == "ltl_completeness" else runner.CTI_TITLE

    exp, mismatch = _cross_check_explicit(pipe_res, sem_final, final_steps, max_states, reference_timeout)
    if mismatch is not None:
        raise domain_engine.DomainMismatchError(
            f"DOMAIN MISMATCH on {source_name or '<spec>'} (declarative domain '{schema.name}'): {mismatch}"
        )

    is_verdict = pipe_res.status in ("VERIFIED", "VIOLATION")
    if exp is None:
        if require_reference:
            return domain_engine.DomainVerifyResult(
                status="INCONCLUSIVE",
                mode=decl_spec.mode,
                phase="explicit_budget",
                translator_trace=pipe_res.trace,
                translator_loop_start=pipe_res.loop_start,
                assurance="none",
                tv_status=tv.status,
                detail=(
                    f"explicit search exceeded budget (max_states={max_states}, timeout={reference_timeout:g}s) "
                    f"under --require-reference; pipeline said {pipe_res.status}; 1-step TV passed ({tv.summary()})"
                ),
            )
        if is_verdict:
            assurance = "declarative_tv"
            exp_note = f"explicit search skipped (over budget; {tv.summary()})"
        else:
            assurance = "none"
            exp_note = f"explicit search skipped (over budget; 1-step TV passed; {tv.summary()})"
    elif decl_spec.mode == "ltl" and exp.status == "VIOLATION" and pipe_res.status == "VERIFIED":
        return domain_engine.DomainVerifyResult(
            status="INCONCLUSIVE",
            mode=decl_spec.mode,
            phase="bounded_ltl_beyond_bound",
            trace=None,
            loop_start=None,
            translator_trace=pipe_res.trace,
            translator_loop_start=pipe_res.loop_start,
            assurance="none",
            tv_status=tv.status,
            detail=(
                f"NO LASSO WITHIN {final_steps} STEPS (bounded LTL), but explicit search found an infinite fair "
                f"counterexample beyond this bound ({exp.states} states); increase `{schema.keywords['steps']}` "
                f"or use `mode ltl_complete`; 1-step TV passed ({tv.summary()})"
            ),
        )
    elif pipe_res.status == "VACUOUS" and pipe_res.phase == "fair_run" and exp.status != "VACUOUS":
        assurance = "none"
        exp_note = (
            f"no fair lasso of exact length {final_steps} (explicit search ran over {exp.states} states "
            f"and found fair cycles at another period; 1-step TV passed; {tv.summary()})"
        )
    elif not is_verdict:
        assurance = "none"
        if pipe_res.status == "VACUOUS":
            exp_note = f"cross-checked by explicit search ({exp.states} states); 1-step TV passed ({tv.summary()})"
        else:
            exp_note = (
                f"explicit search ran ({exp.states} states, reported {exp.status}); "
                f"1-step TV passed ({tv.summary()})"
            )
    else:
        assurance = "declarative_tv_explore"
        exp_note = f"cross-checked by explicit search ({exp.states} states); 1-step TV passed ({tv.summary()})"

    if emit_xry_path is not None and is_verdict:
        try:
            emit_xry_path.parent.mkdir(parents=True, exist_ok=True)
            emit_xry_path.write_text(xry_text, encoding="utf-8")
        except OSError as e:
            raise XiryuError(f"cannot write --emit-xry {emit_xry_path}: {e.strerror or e}") from e

    detail = f"{pipe_res.detail}; {exp_note}" if pipe_res.detail else exp_note
    return domain_engine.DomainVerifyResult(
        status=pipe_res.status,
        mode=decl_spec.mode,
        phase=pipe_res.phase,
        trace=None,
        loop_start=None,
        detail=detail,
        translator_trace=pipe_res.trace,
        translator_loop_start=pipe_res.loop_start,
        reference_witness=witness,
        witness_title=witness_title,
        assurance=assurance,
        tv_status=tv.status,
    )


def verify_declarative_specs(
    schema_path: Path,
    spec_paths: list[Path],
    *,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    verbose: bool = False,
    require_reference: bool = False,
    reference_timeout: float = 60.0,
    max_states: int = DEFAULT_EXPLICIT_MAX_STATES,
) -> list[tuple[Path, runner.VerifyResult | None, BaseException | None]]:
    """Verify one or more spec files against a declarative DSFL schema."""
    import domain_engine

    schema = load_declarative_schema(schema_path)
    out: list[tuple[Path, runner.VerifyResult | None, BaseException | None]] = []
    for sp in spec_paths:
        try:
            text = _read_input(sp)
            base_dir, source_name = runner.include_base(sp)
            if source_name is None:
                source_name = str(sp)
            res = _verify_one_declarative(
                schema,
                text,
                base_dir=base_dir,
                source_name=source_name,
                emit_xry_path=emit_xry,
                auto_steps=auto_steps,
                require_reference=require_reference,
                reference_timeout=reference_timeout,
                max_states=max_states,
            )
            out.append((sp, res, None))
        except (bc.XrySpecError, domain_engine.DomainMismatchError, XiryuError) as e:
            out.append((sp, None, e))
        except Exception as e:
            out.append((sp, None, XiryuError(f"{type(e).__name__}: {e}")))
    return out


@dataclass(frozen=True)
class ReachabilityExploreResult:
    """Result of explicit BFS reachability exploration over Path B `BSemantics`."""

    explored_states: int
    truncated: bool
    reached_wf_states: frozenset[str]
    fired_actions: frozenset[str]


def explore_reachability(
    sem: domain_tv.BSemantics,
    *,
    max_states: int = DEFAULT_EXPLICIT_MAX_STATES,
    timeout_s: float = 30.0,
    max_depth: int | None = None,
    respect_bmc_horizon: bool = True,
) -> ReachabilityExploreResult:
    """Explore reachable states and fired transitions over Path B `BSemantics` via explicit BFS."""
    import sys

    names = [v.name for v in sem.vars]
    has_wf = "wf_state" in names
    key = lambda st: tuple(st[n] for n in names)  # noqa: E731
    deadline = time.monotonic() + timeout_s if timeout_s > 0 else time.monotonic()
    bound = max_depth if max_depth is not None else (sem.horizon if respect_bmc_horizon and sem.mode == "bmc" else None)

    seen: set[tuple] = set()
    reached_wf: set[str] = set()
    frontier: list[dict] = []
    fired_actions: set[str] = set()
    truncated = False

    old_limit = sys.getrecursionlimit()
    if old_limit < 2000:
        sys.setrecursionlimit(2000)
    try:
        init_expr = domain_tv._fold(("and", (sem.init, sem.assume)))
        init_states = domain_tv._models(sem, init_expr, "cur", max_states, deadline=deadline)
        for st in init_states:
            k = key(st)
            if k in seen:
                continue
            if len(seen) >= max_states:
                raise domain_tv.ExploreBudget(f"more than {max_states} states")
            seen.add(k)
            if has_wf:
                reached_wf.add(st["wf_state"])
            frontier.append(st)

        depth = 0
        while frontier and (bound is None or depth < bound):
            depth += 1
            domain_tv._check_deadline(deadline)
            nxt: list[dict] = []
            for st in frontier:
                domain_tv._check_deadline(deadline)
                for t in sem.transitions:
                    res = domain_tv._subst(t.rel, "cur", st)
                    for st2 in domain_tv._models(sem, res, "next", max_states, deadline=deadline):
                        if not domain_tv.eval_b(sem.assume, st2, None):
                            continue
                        # Record firing even when `st2` was already visited (cycles / self-loops).
                        fired_actions.add(t.name)
                        k2 = key(st2)
                        if k2 in seen:
                            continue
                        if len(seen) >= max_states:
                            raise domain_tv.ExploreBudget(f"more than {max_states} states")
                        seen.add(k2)
                        if has_wf:
                            reached_wf.add(st2["wf_state"])
                        nxt.append(st2)
            frontier = nxt
    except domain_tv.ExploreBudget:
        truncated = True
    finally:
        if old_limit < 2000:
            sys.setrecursionlimit(old_limit)

    return ReachabilityExploreResult(
        explored_states=len(seen),
        truncated=truncated,
        reached_wf_states=frozenset(reached_wf),
        fired_actions=frozenset(fired_actions),
    )


# ------------------------------------------------------------------ Declarative Gate (`domain check`)
def run_declarative_gate(schema_path: Path) -> tuple[bool, dict[str, Any]]:
    """Validate a declarative `.toml` schema, all `[[examples]]`, and custom property macros."""
    schema = load_declarative_schema(schema_path)
    report: dict[str, Any] = {
        "domain": schema.name,
        "schema": str(schema.path),
        "examples_total": len(schema.examples),
        "examples_passed": 0,
        "failures": [],
    }
    print(f"[domain] Checking declarative DSFL '{schema.name}' ({schema.path})...")

    passed_expects: set[str] = set()
    used_in_examples: set[str] = set()
    used_expr_in_examples: set[str] = set()
    used_effect_in_examples: set[str] = set()
    examples_by_expr_macro: dict[str, list[SchemaExample]] = {}
    examples_by_effect_macro: dict[str, list[SchemaExample]] = {}
    violation_examples_by_macro: dict[str, list[SchemaExample]] = {}
    verified_examples_by_macro: dict[str, list[SchemaExample]] = {}
    verified_meta_by_example: dict[str, tuple[DeclarativeSpec, domain_tv.BSemantics]] = {}

    if not schema.examples:
        msg = "declarative schema must define [[examples]] with at least one VERIFIED and one VIOLATION case"
        report["failures"].append(msg)
        print(f"[domain]   FAIL: {msg}")

    for ex in schema.examples:
        if ex.expect == "SPEC ERROR":
            try:
                decl_spec = parse_declarative_spec(
                    schema,
                    ex.spec,
                    base_dir=schema.path.parent,
                    source_name=f"{schema.path.name}#example:{ex.name}",
                )
                bc.parse_spec(emit_xry(decl_spec))
                domain_tv.parse_semantics(build_semantics(decl_spec))
            except bc.XrySpecError as e:
                if ex.expect_error and ex.expect_error not in str(e):
                    msg = f"example {ex.name!r}: SPEC ERROR {str(e)!r} missing expected substring {ex.expect_error!r}"
                    report["failures"].append(msg)
                    print(f"[domain]   FAIL: {msg}")
                else:
                    report["examples_passed"] += 1
                    passed_expects.add("SPEC ERROR")
                    print(f"[domain]   example {ex.name}: ok (expected SPEC ERROR)")
            except Exception as e:
                msg = f"example {ex.name!r}: expected SPEC ERROR, got {type(e).__name__}: {e}"
                report["failures"].append(msg)
                print(f"[domain]   FAIL: {msg}")
            else:
                msg = f"example {ex.name!r}: expected SPEC ERROR, but spec parsed and lowered cleanly"
                report["failures"].append(msg)
                print(f"[domain]   FAIL: {msg}")
            continue

        meta: dict[str, Any] = {}
        try:
            res = _verify_one_declarative(
                schema,
                ex.spec,
                base_dir=schema.path.parent,
                source_name=f"{schema.path.name}#example:{ex.name}",
                emit_xry_path=None,
                auto_steps=ex.auto_steps,
                require_reference=False,
                reference_timeout=60.0,
                max_states=DEFAULT_EXPLICIT_MAX_STATES,
                meta_out=meta,
            )
        except Exception as e:
            msg = f"example {ex.name!r}: expected {ex.expect}, failed with {type(e).__name__}: {e}"
            report["failures"].append(msg)
            print(f"[domain]   FAIL: {msg}")
            continue

        if res.status != ex.expect:
            msg = f"example {ex.name!r}: expected {ex.expect}, got {res.status} ({res.detail})"
            report["failures"].append(msg)
            print(f"[domain]   FAIL: {msg}")
        else:
            report["examples_passed"] += 1
            passed_expects.add(ex.expect)
            if ex.expect == "VERIFIED" and "decl_spec" in meta and "sem_final" in meta:
                verified_meta_by_example[ex.name] = (meta["decl_spec"], meta["sem_final"])
            for mname in meta.get("used_macros", ()):
                used_in_examples.add(mname)
                if ex.expect == "VIOLATION":
                    violation_examples_by_macro.setdefault(mname, []).append(ex)
                elif ex.expect == "VERIFIED":
                    verified_examples_by_macro.setdefault(mname, []).append(ex)
            for em in meta.get("used_expr_macros", ()):
                used_expr_in_examples.add(em)
                examples_by_expr_macro.setdefault(em, []).append(ex)
            for efm in meta.get("used_effect_macros", ()):
                used_effect_in_examples.add(efm)
                examples_by_effect_macro.setdefault(efm, []).append(ex)
            print(f"[domain]   example {ex.name}: ok ({res.status}; {res.detail})")

    if schema.examples and not ({"VERIFIED", "VIOLATION"} <= passed_expects):
        missing = [k for k in ("VERIFIED", "VIOLATION") if k not in passed_expects]
        msg = f"[[examples]] must pass at least one VERIFIED and one VIOLATION case (missing: {', '.join(missing)})"
        report["failures"].append(msg)
        print(f"[domain]   FAIL: {msg}")

    for pname in schema.own_properties:
        if pname not in used_in_examples:
            msg = f"custom macro {pname!r} is not exercised by any passing [[examples]] entry"
            report["failures"].append(msg)
            print(f"[domain]   FAIL: {msg}")
            continue
        macro_obj = schema.properties[pname]
        if macro_obj.kind in ("assume", "init"):
            ver_exs = verified_examples_by_macro.get(pname, [])
            if not ver_exs:
                msg = f"custom macro {pname!r} ({macro_obj.kind}) has no VERIFIED example confirming it is non-vacuous"
                report["failures"].append(msg)
                print(f"[domain]   FAIL: {msg}")
                continue
            caught = False
            frozen_only = False
            for vex in ver_exs:
                mut_res = _verify_one_declarative(
                    schema,
                    vex.spec,
                    base_dir=schema.path.parent,
                    source_name=f"{schema.path.name}#macro_check:{pname}:{vex.name}",
                    emit_xry_path=None,
                    auto_steps=vex.auto_steps,
                    require_reference=False,
                    reference_timeout=60.0,
                    max_states=DEFAULT_EXPLICIT_MAX_STATES,
                    disabled_macros=frozenset({pname}),
                )
                if mut_res.status != "VERIFIED":
                    vex_art = verified_meta_by_example.get(vex.name)
                    if vex_art is not None:
                        vex_decl, vex_sem = vex_art
                        non_stutter = [a for a in vex_decl.actions if not a.is_stutter]
                        if non_stutter:
                            reach = explore_reachability(
                                vex_sem,
                                max_depth=(max(1, vex_sem.horizon) if vex_sem.mode == "bmc" else None),
                            )
                            fired_non_stutter = any(a.xry_name in reach.fired_actions for a in non_stutter)
                            if not fired_non_stutter and not reach.truncated:
                                frozen_only = True
                                continue
                    caught = True
                    break
            if not caught:
                if frozen_only:
                    msg = f"custom macro {pname!r} freezes all transitions (possible violation masking)"
                else:
                    msg = (
                        f"custom macro {pname!r} appears vacuous/dead: "
                        "disabling it did not change its VERIFIED example"
                    )
                report["failures"].append(msg)
                print(f"[domain]   FAIL: {msg}")
            continue
        viol_exs = violation_examples_by_macro.get(pname, [])
        if not viol_exs:
            msg = f"custom macro {pname!r} has no VIOLATION example confirming it is non-vacuous"
            report["failures"].append(msg)
            print(f"[domain]   FAIL: {msg}")
            continue
        caught = False
        for vex in viol_exs:
            mut_res = _verify_one_declarative(
                schema,
                vex.spec,
                base_dir=schema.path.parent,
                source_name=f"{schema.path.name}#macro_check:{pname}:{vex.name}",
                emit_xry_path=None,
                auto_steps=vex.auto_steps,
                require_reference=False,
                reference_timeout=60.0,
                max_states=DEFAULT_EXPLICIT_MAX_STATES,
                disabled_macros=frozenset({pname}),
            )
            if mut_res.status != "VIOLATION":
                caught = True
                break
        if not caught:
            msg = f"custom macro {pname!r} appears vacuous/dead: disabling it did not change its VIOLATION example"
            report["failures"].append(msg)
            print(f"[domain]   FAIL: {msg}")

    def _expr_verdict_flipped(orig_expect: str, mut_status: str) -> bool:
        if orig_expect == "VERIFIED":
            return mut_status in ("VIOLATION", "VACUOUS")
        if orig_expect == "VIOLATION":
            return mut_status in ("VERIFIED", "VACUOUS")
        if orig_expect == "VACUOUS":
            return mut_status in ("VERIFIED", "VIOLATION")
        return mut_status != orig_expect

    for ename in schema.own_expr_macros:
        if ename not in used_expr_in_examples:
            msg = f"expression macro {ename!r} is not exercised by any passing [[examples]] entry"
            report["failures"].append(msg)
            print(f"[domain]   FAIL: {msg}")
            continue
        exs_em = examples_by_expr_macro.get(ename, [])
        flipped_true = False
        flipped_false = False
        for ov_val in (True, False):
            for ex_item in exs_em:
                mut_res = _verify_one_declarative(
                    schema,
                    ex_item.spec,
                    base_dir=schema.path.parent,
                    source_name=f"{schema.path.name}#expr_macro_check:{ename}={ov_val}:{ex_item.name}",
                    emit_xry_path=None,
                    auto_steps=ex_item.auto_steps,
                    require_reference=False,
                    reference_timeout=60.0,
                    max_states=DEFAULT_EXPLICIT_MAX_STATES,
                    expr_macro_overrides={ename: ov_val},
                )
                if _expr_verdict_flipped(ex_item.expect, mut_res.status):
                    if ov_val:
                        flipped_true = True
                    else:
                        flipped_false = True
                    break
        if not (flipped_true and flipped_false):
            msg = f"expr macro {ename!r} is vacuous/non-load-bearing on [[examples]]"
            report["failures"].append(msg)
            print(f"[domain]   FAIL: {msg}")

    for efname in schema.own_effect_macros:
        if efname not in used_effect_in_examples:
            msg = f"effect macro {efname!r} is not exercised by any passing [[examples]] entry"
            report["failures"].append(msg)
            print(f"[domain]   FAIL: {msg}")
            continue
        exs_ef = examples_by_effect_macro.get(efname, [])
        flipped_eff = False
        for ex_item in exs_ef:
            mut_res = _verify_one_declarative(
                schema,
                ex_item.spec,
                base_dir=schema.path.parent,
                source_name=f"{schema.path.name}#effect_macro_check:{efname}:{ex_item.name}",
                emit_xry_path=None,
                auto_steps=ex_item.auto_steps,
                require_reference=False,
                reference_timeout=60.0,
                max_states=DEFAULT_EXPLICIT_MAX_STATES,
                disabled_effect_macros=frozenset({efname}),
            )
            if (ex_item.expect == "VERIFIED" and mut_res.status == "VIOLATION") or (
                ex_item.expect == "VIOLATION" and mut_res.status == "VERIFIED"
            ):
                flipped_eff = True
                break
        if not flipped_eff:
            msg = f"effect macro {efname!r} has no observable effect on [[examples]]"
            report["failures"].append(msg)
            print(f"[domain]   FAIL: {msg}")

    passed = not report["failures"]
    if passed:
        print(
            f"[domain] Declarative gate PASSED: {schema.name} "
            f"({report['examples_passed']}/{report['examples_total']} examples verified with 1-step DRAT TV)"
        )
    else:
        print(
            f"[domain] Declarative gate FAILED: {schema.name} "
            f"({len(report['failures'])} failure(s))"
        )
    return passed, report


# ------------------------------------------------------------------ Scaffolding & LLM Forge
def init_declarative_domain(
    out_path: Path,
    *,
    template: str = "workflow",
    name: str | None = None,
    force: bool = False,
) -> int:
    """Create a starter declarative DSFL `.toml` file extending `template`."""
    valid_tmpls = {n for n, _ in list_declarative_templates()}
    if template not in valid_tmpls:
        raise XiryuError(f"unknown template {template!r} (available: {', '.join(sorted(valid_tmpls))})")
    dom_name = name or re.sub(r"[^A-Za-z0-9_]", "_", out_path.stem)
    if not _IDENT_RE.fullmatch(dom_name):
        dom_name = f"dom_{dom_name}"
    if out_path.exists() and not force:
        raise XiryuError(f"{out_path} already exists (use --force to overwrite)")

    if template == "workflow":
        content = f"""[domain]
name = "{dom_name}"
extends = "workflow"
description = "Starter workflow DSFL (customize roles, flags, counters, and properties)"

[properties.must_be_verified]
kind = "forbid"
params = [{{ name = "target", type = "state" }}, {{ name = "flag", type = "flag" }}]
expr = "state == {{target}} and not {{flag}}"

[[examples]]
name = "safe_flow"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
horizon 5
states draft, reviewed, done
initial draft
roles author, reviewer
flags approved

transition review: draft -> reviewed by reviewer set approved
transition finish: reviewed -> done by author when approved

must_be_verified done approved
\"\"\"

[[examples]]
name = "unsafe_skip"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
horizon 5
states draft, reviewed, done
initial draft
roles author, reviewer
flags approved

transition fast_finish: draft -> done by author

must_be_verified done approved
\"\"\"
"""
    elif template == "protocol":
        content = f"""[domain]
name = "{dom_name}"
extends = "protocol"
description = "Starter protocol DSFL supporting induction and complete fair LTL"

[features]
stutter = true

[[examples]]
name = "ping_pong_safe"
expect = "VERIFIED"
spec = \"\"\"
mode induction
steps 1
var req
var ack
init not req and not ack
action request: not req and not ack => next.req
action respond: req and not ack => next.ack
action clear: req and ack => not next.req and not next.ack
invariant not (not req and ack)
\"\"\"

[[examples]]
name = "ping_pong_deadlock"
expect = "VIOLATION"
auto_steps = 5
spec = \"\"\"
mode ltl_complete
steps 1
var req
var ack
init req and not ack
action clear: req and ack => not next.req and not next.ack
weak_fair clear
leads_to req -> ack
\"\"\"
"""
    else:  # state_machine
        content = f"""[domain]
name = "{dom_name}"
extends = "state_machine"
description = "Starter finite-state machine DSFL"

[[examples]]
name = "reach_safe"
expect = "VERIFIED"
spec = \"\"\"
mode induction
steps 1
states idle, active, done
initial idle
flags locked
transition start: idle -> active set locked
transition finish: active -> done
invariant (state != done) or locked
\"\"\"

[[examples]]
name = "unlock_violation"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 3
states idle, active, done
initial idle
flags locked
transition jump: idle -> done
invariant (state != done) or locked
\"\"\"
"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    print(f"[domain-init] Wrote starter declarative DSFL to {out_path}")
    print(f"[domain-init] Next: python3 xiryu.py domain check {out_path}")
    return 0


def _extract_toml_output(stdout: str) -> str:
    m = re.search(r"===\s*FILE:\s*[^=]+===\s*\n(.*?)===\s*END\s*===", stdout, re.S)
    text = m.group(1) if m else stdout
    lines = text.splitlines()
    if len(lines) >= 2 and lines[0].strip().startswith("```") and lines[-1].strip() == "```":
        lines = lines[1:-1]
    res = "\n".join(lines)
    return res + ("\n" if res and not res.endswith("\n") else "")


def forge_declarative_domain(
    name: str,
    req_path: Path,
    llm_cmd_str: str,
    *,
    out_path: Path | None = None,
    force: bool = False,
) -> int:
    """Synthesize a single `.toml` declarative DSFL via one LLM call and run the declarative gate."""
    import domain_forge

    if not _LOWER_DOMAIN_NAME_RE.fullmatch(name):
        raise XiryuError(f"domain name {name!r} must match ^[a-z][a-z0-9_]{{0,63}}$")
    dest = out_path if out_path is not None else (DOMAINS_DIR / name / "domain.toml")
    if dest.exists() and not force:
        raise XiryuError(f"{dest} already exists (use --force to overwrite)")
    try:
        llm_cmd = shlex.split(llm_cmd_str)
    except ValueError as e:
        raise XiryuError(f"--llm-cmd cannot be split ({e}): {llm_cmd_str!r}") from e
    if not llm_cmd:
        raise XiryuError("--llm-cmd is empty")

    sys_prompt = _read_input(FORGE_DECLARATIVE_PROMPT_PATH)
    req_text = _read_input(req_path)
    prompt = f"{sys_prompt}\n\n---\n# Target Domain Name: {name}\n\n# Domain Requirements\n\n{req_text}\n"
    print(f"[domain-forge] Generating declarative DSFL '{name}' via: {' '.join(llm_cmd)}")
    raw_out = domain_forge._run_llm(llm_cmd, prompt)
    toml_text = _extract_toml_output(raw_out)
    if not toml_text.strip():
        raise XiryuError("LLM returned empty declarative TOML output")

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(toml_text, encoding="utf-8")
    print(f"[domain-forge] Wrote {dest} (pure TOML, no Python generated)")
    passed, _ = run_declarative_gate(dest)
    return 0 if passed else 1

