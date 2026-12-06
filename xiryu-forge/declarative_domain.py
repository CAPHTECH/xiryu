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
_CLAUSE_KEYWORDS = frozenset({"when", "set", "clear", "inc", "dec", "reset", "record", "clear_record", "do"})
_VALID_PARAM_TYPES = frozenset(
    {"state", "flag", "int", "enum", "record", "role", "user", "expr", "state_or_flag"}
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
}

DEFAULT_FEATURES: dict[str, Any] = {
    "state_machine": True,
    "initial_required": True,
    "roles": False,
    "users": False,
    "flags": True,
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
    "init",
    "assume",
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
    "include",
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
    kind: str  # "forbid" | "eventually" | "always_eventually"
    params: tuple[PropertyParam, ...]
    optional_when: bool
    distinct_params: tuple[tuple[str, str], ...]
    expr: str = ""
    trigger: str = ""
    goal: str = ""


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
        active.add("assume")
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


def _read_raw_toml_merged(schema_path: Path, visited: list[Path]) -> tuple[dict[str, Any], bool, tuple[str, ...]]:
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

    allowed_top = {"domain", "limits", "features", "keywords", "properties", "defaults", "examples"}
    extra_top = sorted(set(data) - allowed_top)
    if extra_top:
        raise XiryuError(f"{schema_path}: unknown top-level section(s): {', '.join(extra_top)}")

    own_props_tbl = data.get("properties")
    own_prop_names: tuple[str, ...] = ()
    if own_props_tbl is not None:
        if not isinstance(own_props_tbl, dict):
            raise XiryuError(f"{schema_path}: `[properties]` must be a table")
        own_prop_names = tuple(own_props_tbl.keys())

    dom_tbl = data.get("domain")
    if not isinstance(dom_tbl, dict):
        raise XiryuError(f"{schema_path}: missing required `[domain]` table")
    ext = dom_tbl.get("extends")
    if ext is None:
        return copy.deepcopy(data), False, own_prop_names

    parent_path = _resolve_extends_path(ext, schema_path.parent)
    parent_data, _, _ = _read_raw_toml_merged(parent_path, [*visited, resolved])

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

    if "properties" in data:
        if not isinstance(data["properties"], dict):
            raise XiryuError(f"{schema_path}: `[properties]` must be a table")
        merged_props = merged.setdefault("properties", {})
        for pname, pspec in data["properties"].items():
            merged_props[pname] = copy.deepcopy(pspec)

    if "defaults" in data:
        if not isinstance(data["defaults"], dict):
            raise XiryuError(f"{schema_path}: `[defaults]` must be a table")
        mdef = merged.setdefault("defaults", {})
        for dk, dv in data["defaults"].items():
            if not isinstance(dv, list):
                raise XiryuError(f"{schema_path}: `defaults.{dk}` must be a list of strings")
            mdef[dk] = [*mdef.get(dk, []), *dv]

    return merged, True, own_prop_names


def load_declarative_schema(schema_path: Path) -> DeclarativeSchema:
    raw, _inherited, own_props = _read_raw_toml_merged(schema_path, [])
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
    for kk, kv in raw_kw.items():
        if kk not in keywords:
            raise XiryuError(f"{schema_path}: unknown `[keywords]` key {kk!r}")
        if not isinstance(kv, str) or not _IDENT_RE.fullmatch(kv):
            raise XiryuError(f"{schema_path}: `keywords.{kk}` must be a valid identifier, got {kv!r}")
        keywords[kk] = kv

    active = _active_directives(features)
    surface_to_canonical: dict[str, str] = {}
    for canon in sorted(active):
        surf = keywords[canon]
        if surf in surface_to_canonical:
            other = surface_to_canonical[surf]
            raise XiryuError(f"{schema_path}: duplicate surface keyword {surf!r} for `{other}` and `{canon}`")
        surface_to_canonical[surf] = canon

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
        if pkind not in ("forbid", "eventually", "always_eventually"):
            raise XiryuError(
                f"{schema_path}: `[properties.{pname}].kind` must be 'forbid', 'eventually', or 'always_eventually'"
            )
        opt_when = pspec.get("optional_when", False)
        if not isinstance(opt_when, bool):
            raise XiryuError(f"{schema_path}: `[properties.{pname}].optional_when` must be boolean")
        raw_params = pspec.get("params", [])
        if not isinstance(raw_params, list):
            raise XiryuError(f"{schema_path}: `[properties.{pname}].params` must be a list")
        params: list[PropertyParam] = []
        param_names: set[str] = set()
        for rp in raw_params:
            if not isinstance(rp, dict) or not isinstance(rp.get("name"), str) or not _IDENT_RE.fullmatch(rp["name"]):
                raise XiryuError(f"{schema_path}: invalid param in `[properties.{pname}]`: {rp!r}")
            pt = rp.get("type")
            if pt not in _VALID_PARAM_TYPES:
                raise XiryuError(f"{schema_path}: invalid param type {pt!r} in `[properties.{pname}]`")
            if rp["name"] in param_names or (opt_when and rp["name"] == "when"):
                raise XiryuError(f"{schema_path}: duplicate param name {rp['name']!r} in `[properties.{pname}]`")
            param_names.add(rp["name"])
            params.append(PropertyParam(rp["name"], pt))
        distinct_pairs: list[tuple[str, str]] = []
        for pair in pspec.get("distinct_params", []):
            if not isinstance(pair, list) or len(pair) != 2 or not all(x in param_names for x in pair):
                raise XiryuError(f"{schema_path}: invalid `distinct_params` entry {pair!r} in `[properties.{pname}]`")
            distinct_pairs.append((pair[0], pair[1]))

        allowed_placeholders = set(param_names) | ({"when"} if opt_when else set())

        def _check_tmpl(tmpl: Any, field_name: str) -> str:
            if not isinstance(tmpl, str) or not tmpl.strip():
                raise XiryuError(f"{schema_path}: `[properties.{pname}].{field_name}` must be a non-empty string")
            for ph in re.findall(r"\{([^{}]+)\}", tmpl):
                if ph not in allowed_placeholders:
                    raise XiryuError(
                        f"{schema_path}: `[properties.{pname}].{field_name}` references unknown placeholder {{{ph}}}"
                    )
            return tmpl

        if pkind in ("forbid", "eventually"):
            expr_t = _check_tmpl(pspec.get("expr"), "expr")
            properties[pname] = PropertyMacro(
                pname, pkind, tuple(params), opt_when, tuple(distinct_pairs), expr=expr_t
            )
        else:
            trig_t = _check_tmpl(pspec.get("trigger"), "trigger")
            goal_t = _check_tmpl(pspec.get("goal"), "goal")
            properties[pname] = PropertyMacro(
                pname, pkind, tuple(params), opt_when, tuple(distinct_pairs), trigger=trig_t, goal=goal_t
            )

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


@dataclass(frozen=True)
class ActionDef:
    xry_name: str
    label: str
    guard: BoolExpr
    effect: BoolExpr
    modified: tuple[str, ...]  # xry var names modified by this action
    is_stutter: bool = False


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


def _did_you_mean(word: str, candidates: Any) -> str:
    matches = difflib.get_close_matches(word, list(candidates), n=1, cutoff=0.6)
    return f" (did you mean '{matches[0]}'?)" if matches else ""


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
            stripped = raw.strip()
            if stripped == include_kw or stripped.startswith(include_kw + " "):
                if not allow_includes:
                    raise _spec_err(f"`{include_kw}` is disabled in this domain", line_no, cur_file)
                arg = stripped[len(include_kw):].strip()
                if not arg:
                    raise _spec_err(f"`{include_kw}` needs a file path: `{include_kw} <path>`", line_no, cur_file)
                if "#" in arg:
                    raise _spec_err("Trailing `#` comments are not supported", line_no, cur_file)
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
    kind: str  # IDENT | INT | OP | LPAREN | RPAREN | COMMA
    text: str


_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(<->|->|==|!=|<=|>=|[()+\-<>!,@])"
    r"|([0-9]+)"
    r"|([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)"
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
            if op == "(":
                toks.append(_Tok("LPAREN", op))
            elif op == ")":
                toks.append(_Tok("RPAREN", op))
            elif op == ",":
                toks.append(_Tok("COMMA", op))
            else:
                toks.append(_Tok("OP", op))
        elif num is not None:
            toks.append(_Tok("INT", num))
        else:
            assert ident is not None
            toks.append(_Tok("IDENT", ident))
        pos = m.end()
    return toks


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
        self.modified_xry: set[str] = set()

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

    def _split_next_ident(self, tok_text: str) -> tuple[bool, str]:
        if "." not in tok_text:
            return False, tok_text
        pref, name = tok_text.split(".", 1)
        if pref != "next" or not name or "." in name:
            raise self._err(f"invalid dotted identifier {tok_text!r}")
        if not self.allow_next:
            raise self._err(f"`next.` is not allowed in {self.where}")
        return True, name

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

    def _parse_atom(self) -> BoolExpr:
        t = self._peek()
        if t is None:
            raise self._err(f"unexpected end of expression in {self.raw!r}")
        if t.kind == "LPAREN":
            saved_pos = self.pos
            saved_mod = set(self.modified_xry)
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
            self._pop()
            inner = self._parse_iff()
            closing = self._peek()
            if closing is None or closing.kind != "RPAREN":
                raise self._err(f"missing ')' in {self.raw!r}")
            self._pop()
            return inner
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
                self._pop()
                if nt.text not in self.decl_by_domain:
                    raise self._err(
                        f"unknown variable {nt.text!r} in `unchanged(...)`"
                        + _did_you_mean(nt.text, self.decl_by_domain)
                    )
                decl = self.decl_by_domain[nt.text]
                self.modified_xry.add(decl.xry_name)
                names.append(nt.text)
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

        # Distinguish boolean/enum/record atom vs integer comparison.
        if t.kind == "IDENT":
            is_next, vname = self._split_next_ident(t.text)
            decl = self.decl_by_domain.get(vname)
            if decl is not None and decl.kind in ("flag", "var"):
                # Make sure it's not misused with comparison operators.
                self._pop()
                if is_next:
                    self.modified_xry.add(decl.xry_name)
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{vname}` cannot be compared with `{nxt_tok.text}`")
                return BoolRef(vname, positive=True, is_next=is_next)

            if decl is not None and decl.kind in ("state", "enum"):
                self._pop()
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

            if decl is not None and decl.kind == "record":
                self._pop()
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
                rhs_tok = self._peek()
                if rhs_tok is None or rhs_tok.kind != "IDENT":
                    raise self._err(f"expected `none`, a user, or a record slot after `{vname} {op_tok.text}`")
                self._pop()
                is_next2, rname = self._split_next_ident(rhs_tok.text)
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
                    f"unknown record operand {rhs_tok.text!r} (expected `none`, a user, or a record slot)"
                    + _did_you_mean(rname, self.users | self.records | {"none"})
                )

            if decl is None or decl.kind not in ("counter", "int"):
                # Could still be a pure integer constant comparison like `1 == 1` only if valid? Wait: vname is unknown!
                raise self._err(
                    f"unknown identifier {vname!r}" + _did_you_mean(vname, set(self.decl_by_domain) | {"true", "false"})
                )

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
            is_next, vname = self._split_next_ident(t.text)
            decl = self.decl_by_domain.get(vname)
            if decl is None or decl.kind not in ("counter", "int"):
                raise self._err(
                    f"{t.text!r} is not an integer/counter variable"
                    + _did_you_mean(vname, [k for k, d in self.decl_by_domain.items() if d.kind in ("counter", "int")])
                )
            self._pop()
            if is_next:
                self.modified_xry.add(decl.xry_name)
            return IVar(vname, is_next=is_next)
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


def _parse_transition_clauses(body: str, ln: int | None, fn: str | None) -> dict[str, str]:
    """Split `<when|set|clear|inc|dec|reset|record|clear_record|do> ...` clauses at paren depth 0."""
    # Find spans of clause keywords separated by whitespace outside parentheses.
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
            if prev_ok and next_ok and word in _CLAUSE_KEYWORDS:
                spans.append((i, j, word))
            i = j
        else:
            i += 1

    clauses: dict[str, str] = {}
    if not spans:
        if body.strip():
            raise _spec_err(f"unrecognized trailing transition clause: {body.strip()!r}", ln, fn)
        return clauses
    if body[: spans[0][0]].strip():
        raise _spec_err(f"unexpected text before `{spans[0][2]}`: {body[: spans[0][0]].strip()!r}", ln, fn)
    for idx, (_s, e, kw) in enumerate(spans):
        if kw in clauses:
            raise _spec_err(f"duplicate `{kw}` clause in transition", ln, fn)
        nxt_start = spans[idx + 1][0] if idx + 1 < len(spans) else n
        val = body[e:nxt_start].strip()
        if not val:
            raise _spec_err(f"`{kw}` clause cannot be empty", ln, fn)
        clauses[kw] = val
    return clauses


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

    raw_items: dict[str, list[tuple[int, str | None, str]]] = {
        k: []
        for k in (
            "init",
            "assume",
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
    macro_calls: list[tuple[int, str | None, str, str]] = []

    all_active_surfaces = set(schema.surface_to_canonical) | set(schema.properties)

    for sl in resolved:
        ln, fn = sl.line_no, sl.file
        line = sl.text.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        head = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        canon = schema.surface_to_canonical.get(head)
        if canon is None:
            if head in schema.properties:
                if not rest:
                    raise _spec_err(f"`{head}` requires arguments", ln, fn)
                macro_calls.append((ln, fn, head, rest))
                continue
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
                if fl in flags:
                    raise _spec_err(f"duplicate flag {fl!r}", ln, fn)
                flags.append(fl)
        elif canon == "var":
            if not _IDENT_RE.fullmatch(rest):
                raise _spec_err(f"invalid bool variable name {rest!r}", ln, fn)
            vars_bool.append(rest)
        elif canon == "counter":
            m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+(?:0\.\.)?(\d+)", rest)
            if not m:
                raise _spec_err(f"`{head}` needs `<name> <max>` (or `<name> 0..<max>`), got {rest!r}", ln, fn)
            cname, hi = m.group(1), int(m.group(2))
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
            vals = [v.strip() for v in vals_raw.split("|")]
            if not vals or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in vals):
                raise _spec_err(f"invalid enum values in `{line}`", ln, fn)
            if len(set(vals)) != len(vals):
                raise _spec_err(f"duplicate value in enum {ename!r}", ln, fn)
            if len(vals) > schema.limits["max_enum_values"] or len(vals) > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"enum {ename!r} has {len(vals)} values (> max_enum_values={schema.limits['max_enum_values']})",
                    ln,
                    fn,
                )
            enums.append((ename, tuple(vals)))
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

    if len(flags) + len(vars_bool) > schema.limits["max_flags"]:
        raise _spec_err(
            f"too many boolean variables ({len(flags) + len(vars_bool)} > max_flags={schema.limits['max_flags']})",
            None,
            source_name,
        )
    if len(counters) + len(ints) > schema.limits["max_ints"]:
        raise _spec_err(
            f"too many integer variables ({len(counters) + len(ints)} > max_ints={schema.limits['max_ints']})",
            None,
            source_name,
        )
    total_enums = (1 if states else 0) + len(records) + len(enums)
    if total_enums > schema.limits["max_enums"]:
        raise _spec_err(
            f"too many enum variables ({total_enums} > max_enums={schema.limits['max_enums']})", None, source_name
        )

    # Check identifier disjointness & build VarDecls
    decls: list[VarDecl] = []
    decl_by_domain: dict[str, VarDecl] = {}
    reserved_vars = set(_RESERVED_BASE)
    if users or records:
        reserved_vars.update({"none", "actor", "has_role"})
    if schema.features["state_machine"]:
        reserved_vars.add("state")
        reserved_vars.update(_CLAUSE_KEYWORDS)

    def _add_decl(d: VarDecl) -> None:
        if d.domain_name in decl_by_domain:
            raise _spec_err(f"duplicate declaration of {d.domain_name!r}", None, source_name)
        if d.domain_name != "state" and d.domain_name in reserved_vars:
            raise _spec_err(f"variable name {d.domain_name!r} is reserved in this domain", None, source_name)
        if users and (d.domain_name in users or d.domain_name in role_set):
            raise _spec_err(f"variable name {d.domain_name!r} collides with a user or role", None, source_name)
        decl_by_domain[d.domain_name] = d
        decls.append(d)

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

    if not decls:
        raise _spec_err("spec declares no state variables", None, source_name)

    state_set = set(states)
    user_set = set(users)
    rec_set = set(records)

    if mode in ("ltl", "ltl_complete") and steps < 1:
        raise _spec_err(f"`mode {mode}` requires `{schema.keywords['steps']} >= 1` for lasso loop detection", *steps_loc)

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
    ) -> tuple[BoolExpr, set[str]]:
        p = _ExprParser(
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
        )
        return p.parse_full()

    # Initializations (initial state, flags=false, counters=0, records=none, plus explicit init directives)
    inits: list[BoolExpr] = []
    if initial_state is not None:
        inits.append(StateEq(initial_state, positive=True))
    for f in flags:
        inits.append(BoolRef(f, positive=False))
    for cname, lo, hi in counters:
        init_v = 0 if lo <= 0 <= hi else lo
        inits.append(IntCmp("==", IVar(cname), IConst(init_v)))
    for rname in records:
        inits.append(RecEqUser(rname, "none", positive=True))
    for ln, fn, e_str in raw_items["init"]:
        e_ast, _ = _parse_expr(e_str, ln, fn, schema.keywords["init"])
        inits.append(e_ast)

    # Assumptions (`assume` + `[defaults].assumes`)
    assumes: list[BoolExpr] = []
    for e_str in schema.defaults_assumes:
        e_ast, _ = _parse_expr(e_str, None, str(schema.path), "defaults.assumes")
        assumes.append(e_ast)
    for ln, fn, e_str in raw_items["assume"]:
        e_ast, _ = _parse_expr(e_str, ln, fn, schema.keywords["assume"])
        assumes.append(e_ast)

    # Parse `transition` and `action` declarations
    seen_tr_names: set[str] = set()
    parsed_transitions: list[
        tuple[int, str | None, str, str, str, tuple[str, ...], BoolExpr, list[BoolExpr], set[str], tuple[str, ...]]
    ] = []
    raw_actions: list[ActionDef] = []

    for ln, fn, body in raw_items["transition"]:
        if ":" not in body:
            raise _spec_err(f"`{schema.keywords['transition']}` needs `<name>: <src> -> <dst> ...`", ln, fn)
        tname_raw, rest_tr = body.split(":", 1)
        tname = tname_raw.strip()
        if not _IDENT_RE.fullmatch(tname) or (users and "__" in tname):
            raise _spec_err(f"invalid transition name {tname!r}", ln, fn)
        if tname in seen_tr_names or tname in decl_by_domain or tname in user_set or tname in role_set:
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
        if tail.startswith("by ") or tail == "by":
            after_by = tail[2:].strip()
            clause_pos = len(after_by)
            for kw in _CLAUSE_KEYWORDS:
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

        clauses = _parse_transition_clauses(tail, ln, fn)
        guard_parts: list[BoolExpr] = []
        if src != "*":
            guard_parts.append(StateEq(src, positive=True))
        if "when" in clauses:
            w_ast, _ = _parse_expr(
                clauses["when"],
                ln,
                fn,
                f"transition {tname} when",
                allow_next=False,
                allow_actor=bool(users),
            )
            guard_parts.append(w_ast)

        eff_parts: list[BoolExpr] = []
        mod_xry: set[str] = set()
        if dst != "*":
            eff_parts.append(StateEq(dst, positive=True, is_next=True))
            mod_xry.add(decl_by_domain["state"].xry_name)

        set_bools = set(_parse_ident_list(clauses["set"], "set", ln, fn)) if "set" in clauses else set()
        clr_bools = set(_parse_ident_list(clauses["clear"], "clear", ln, fn)) if "clear" in clauses else set()
        overlap_b = sorted(set_bools & clr_bools)
        if overlap_b:
            raise _spec_err(f"transition {tname!r} both sets and clears {', '.join(overlap_b)}", ln, fn)
        for bname in sorted(set_bools | clr_bools):
            bd = decl_by_domain.get(bname)
            if bd is None or bd.kind not in ("flag", "var"):
                raise _spec_err(f"transition {tname!r}: unknown boolean {bname!r}", ln, fn)
            mod_xry.add(bd.xry_name)
            eff_parts.append(BoolRef(bname, positive=(bname in set_bools), is_next=True))

        inc_ints = _parse_ident_list(clauses["inc"], "inc", ln, fn) if "inc" in clauses else []
        dec_ints = _parse_ident_list(clauses["dec"], "dec", ln, fn) if "dec" in clauses else []
        rst_ints = _parse_ident_list(clauses["reset"], "reset", ln, fn) if "reset" in clauses else []
        seen_int_ops: set[str] = set()
        for kind_op, lst in (("inc", inc_ints), ("dec", dec_ints), ("reset", rst_ints)):
            for iname in lst:
                if iname in seen_int_ops:
                    raise _spec_err(f"transition {tname!r} modifies counter/int {iname!r} multiple times", ln, fn)
                seen_int_ops.add(iname)
                id_decl = decl_by_domain.get(iname)
                if id_decl is None or id_decl.kind not in ("counter", "int"):
                    raise _spec_err(f"transition {tname!r}: unknown counter/int {iname!r}", ln, fn)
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

        rec_slots = _parse_ident_list(clauses["record"], "record", ln, fn) if "record" in clauses else []
        clr_rec_slots = (
            _parse_ident_list(clauses["clear_record"], "clear_record", ln, fn) if "clear_record" in clauses else []
        )
        if (rec_slots or clr_rec_slots) and not users:
            raise _spec_err(f"`record`/`clear_record` require at least one `{schema.keywords['user']}`", ln, fn)
        overlap_r = sorted(set(rec_slots) & set(clr_rec_slots))
        if overlap_r:
            raise _spec_err(f"transition {tname!r} both records and clears {', '.join(overlap_r)}", ln, fn)
        for sname in rec_slots + clr_rec_slots:
            if sname not in rec_set:
                raise _spec_err(f"transition {tname!r}: unknown record slot {sname!r}", ln, fn)
            mod_xry.add(decl_by_domain[sname].xry_name)
        for sname in clr_rec_slots:
            eff_parts.append(RecEqUser(sname, "none", positive=True, is_next=True))

        if "do" in clauses:
            do_expr, do_mods = _parse_expr(clauses["do"], ln, fn, f"transition {tname} do", allow_next=True)
            mod_xry.update(do_mods)
            eff_parts.append(do_expr)

        raw_guard = BAnd(tuple(guard_parts)) if guard_parts else BConst(True)
        parsed_transitions.append((ln, fn, tname, src, dst, tuple(tr_roles), raw_guard, eff_parts, mod_xry, tuple(rec_slots)))

    for ln, fn, body in raw_items["action"]:
        if ":" not in body or "=>" not in body:
            raise _spec_err(f"`{schema.keywords['action']}` needs `<name>: <guard> => <effect>`", ln, fn)
        aname_raw, rest_a = body.split(":", 1)
        aname = aname_raw.strip()
        if not _IDENT_RE.fullmatch(aname) or (users and "__" in aname):
            raise _spec_err(f"invalid action name {aname!r}", ln, fn)
        if aname in seen_tr_names or aname in decl_by_domain or aname in user_set or aname in role_set:
            raise _spec_err(f"action name {aname!r} is already used", ln, fn)
        seen_tr_names.add(aname)
        guard_s, eff_s = rest_a.split("=>", 1)
        guard_ast, _ = _parse_expr(guard_s.strip(), ln, fn, f"action {aname} guard")
        eff_ast, mod_xry = _parse_expr(eff_s.strip(), ln, fn, f"action {aname} effect", allow_next=True)
        raw_actions.append(ActionDef(f"act_{aname}", aname, guard_ast, eff_ast, tuple(sorted(mod_xry))))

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

    for _ln, _fn, tname, _src, _dst, tr_roles, raw_guard, eff_parts, mod_xry, rec_slots in parsed_transitions:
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
                xname = f"act_{tname}"
                actions.append(ActionDef(xname, tname, BConst(False), BConst(True), ()))
                transition_meta[tname] = TransitionMeta(tname, tr_roles, BConst(False), ())
            else:
                act_names: list[str] = []
                for u in elig_users:
                    xname = f"act_{len(tname)}_{tname}__{u}"
                    u_guard = _substitute_actor_in_expr(raw_guard, u)
                    u_eff_parts = list(eff_parts)
                    for slot in rec_slots:
                        u_eff_parts.append(RecEqUser(slot, u, positive=True, is_next=True))
                    u_eff = BAnd(tuple(u_eff_parts)) if u_eff_parts else BConst(True)
                    actions.append(ActionDef(xname, f"{tname} by {u}", u_guard, u_eff, tuple(sorted(mod_xry))))
                    act_names.append(xname)
                transition_meta[tname] = TransitionMeta(tname, tr_roles, raw_guard, tuple(act_names))
        else:
            disabled = any((r, tname) in denied_role_tr for r in tr_roles)
            xname = f"act_{tname}"
            guard_fin = BConst(False) if disabled else raw_guard
            eff_fin = BAnd(tuple(eff_parts)) if eff_parts else BConst(True)
            actions.append(ActionDef(xname, tname, guard_fin, eff_fin, tuple(sorted(mod_xry))))
            transition_meta[tname] = TransitionMeta(tname, tr_roles, guard_fin, (xname,) if not disabled else ())

    for ra in raw_actions:
        actions.append(ra)
        transition_meta[ra.label] = TransitionMeta(ra.label, (), ra.guard, (ra.xry_name,))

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
            e_ast, _ = _parse_expr(e_str, None, str(schema.path), "defaults.forbids")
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

        subs: dict[str, str] = {}
        for p, arg in zip(macro.params, raw_args):
            if p.kind == "state":
                if arg not in state_set:
                    raise _spec_err(f"`{mname}`: unknown state {arg!r}" + _did_you_mean(arg, states), ln, fn)
                subs[p.name] = arg
            elif p.kind == "flag":
                d = decl_by_domain.get(arg)
                if d is None or d.kind not in ("flag", "var"):
                    raise _spec_err(
                        f"`{mname}`: unknown flag/bool {arg!r}"
                        + _did_you_mean(arg, [k for k, v in decl_by_domain.items() if v.kind in ("flag", "var")]),
                        ln,
                        fn,
                    )
                subs[p.name] = arg
            elif p.kind == "int":
                d = decl_by_domain.get(arg)
                if d is None or d.kind not in ("counter", "int"):
                    raise _spec_err(f"`{mname}`: unknown int/counter {arg!r}", ln, fn)
                subs[p.name] = arg
            elif p.kind == "enum":
                d = decl_by_domain.get(arg)
                if d is None or d.kind != "enum":
                    raise _spec_err(f"`{mname}`: unknown enum {arg!r}", ln, fn)
                subs[p.name] = arg
            elif p.kind == "record":
                if arg not in rec_set:
                    raise _spec_err(f"`{mname}`: unknown record slot {arg!r}" + _did_you_mean(arg, records), ln, fn)
                subs[p.name] = arg
            elif p.kind == "role":
                if arg not in role_set:
                    raise _spec_err(f"`{mname}`: unknown role {arg!r}" + _did_you_mean(arg, roles), ln, fn)
                subs[p.name] = arg
            elif p.kind == "user":
                if arg not in user_set:
                    raise _spec_err(f"`{mname}`: unknown user {arg!r}" + _did_you_mean(arg, users), ln, fn)
                subs[p.name] = arg
            elif p.kind == "state_or_flag":
                if arg.startswith("state:"):
                    st_name = arg[6:]
                    if st_name not in state_set:
                        raise _spec_err(f"`{mname}`: unknown state {st_name!r}" + _did_you_mean(st_name, states), ln, fn)
                    subs[p.name] = f"state == {st_name}"
                elif arg.startswith("flag:"):
                    fl_name = arg[5:]
                    d = decl_by_domain.get(fl_name)
                    if d is None or d.kind not in ("flag", "var"):
                        raise _spec_err(f"`{mname}`: unknown flag {fl_name!r}", ln, fn)
                    subs[p.name] = fl_name
                else:
                    in_s = arg in state_set
                    d = decl_by_domain.get(arg)
                    in_f = d is not None and d.kind in ("flag", "var")
                    if in_s and in_f:
                        raise _spec_err(f"`{mname}`: {arg!r} is both a state and a flag; use `state:{arg}` or `flag:{arg}`", ln, fn)
                    if in_s:
                        subs[p.name] = f"state == {arg}"
                    elif in_f:
                        subs[p.name] = arg
                    else:
                        raise _spec_err(
                            f"`{mname}`: unknown state or flag {arg!r}"
                            + _did_you_mean(arg, set(states) | set(flags) | set(vars_bool)),
                            ln,
                            fn,
                        )
            elif p.kind == "expr":
                # Validate expression cleanly first
                _parse_expr(arg, ln, fn, mname)
                subs[p.name] = f"({arg})"

        for p1, p2 in macro.distinct_params:
            if subs[p1] == subs[p2]:
                raise _spec_err(f"`{mname}` requires distinct `{p1}` and `{p2}` (got {subs[p1]!r})", ln, fn)

        if macro.optional_when:
            _parse_expr(when_str, ln, fn, f"{mname} when")
            subs["when"] = f"({when_str})"

        def _expand(tmpl: str) -> BoolExpr:
            expanded = re.sub(r"\{([^{}]+)\}", lambda m: subs[m.group(1)], tmpl)
            ast, _ = _parse_expr(expanded, ln, fn, mname)
            return ast

        if mname not in used_macros:
            used_macros.append(mname)
        ev_expr = _expand(macro.expr) if macro.kind in ("forbid", "eventually") else None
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
                e_ast, _ = _parse_expr(fstr, None, str(schema.path), "defaults.fair", allow_next=True)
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
    meta_out: dict[str, Any] | None = None,
) -> runner.VerifyResult:
    import sys
    import domain_engine

    decl_spec = parse_declarative_spec(
        schema, spec_text, base_dir=base_dir, source_name=source_name, disabled_macros=disabled_macros
    )
    if meta_out is not None:
        meta_out["used_macros"] = decl_spec.used_macros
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
    violation_examples_by_macro: dict[str, list[SchemaExample]] = {}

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
            for mname in meta.get("used_macros", ()):
                used_in_examples.add(mname)
                if ex.expect == "VIOLATION":
                    violation_examples_by_macro.setdefault(mname, []).append(ex)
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

