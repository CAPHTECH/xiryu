"""Declarative domain discovery and Rust schema metadata for Python clients."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import rust_bridge
from runner import XiryuError

DOMAINS_DIR = Path(__file__).resolve().parent.parent / "domains"
TEMPLATES_DIR = Path(__file__).resolve().parent / "declarative_templates"

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DOMAIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

_RESERVED_BASE = frozenset({"not", "and", "or", "next", "unchanged", "true", "false"})
_CLAUSE_KEYWORDS = frozenset(
    {"when", "set", "clear", "inc", "dec", "reset", "record", "clear_record", "do", "havoc", "apply"}
)
_QUEUE_CLAUSE_KEYWORDS = frozenset({"enqueue", "dequeue"})
_BAG_CLAUSE_KEYWORDS = frozenset({"enqueue", "dequeue", "drop", "duplicate"})
_MAP_CLAUSE_KEYWORDS = frozenset({"insert", "remove"})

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
    "map",
    "set",
    "rel",
    "struct",
    "type",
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
    | _MAP_CLAUSE_KEYWORDS
    | frozenset({"forall", "exists", "count", "in", "actor", "has_role", "none", "state", "by"})
)

DEFAULT_EXPLICIT_MAX_STATES = 50_000


@dataclass(frozen=True)
class SchemaExample:
    name: str
    expect: str
    spec: str
    auto_steps: int | None = None
    expect_error: str | None = None


@dataclass(frozen=True)
class PropertyMacro:
    kind: str


@dataclass(frozen=True)
class DeclarativeSchema:
    path: Path
    name: str
    default_mode: str
    features: dict[str, bool]
    keywords: dict[str, str]
    surface_to_canonical: dict[str, str]
    properties: dict[str, PropertyMacro]
    expr_macros: tuple[str, ...]
    effect_macros: tuple[str, ...]
    own_expr_macros: tuple[str, ...]
    own_effect_macros: tuple[str, ...]
    defaults_forbids: tuple[str, ...]
    examples: tuple[SchemaExample, ...]


def load_declarative_schema(schema_path: Path) -> DeclarativeSchema:
    path = schema_path.absolute()
    data = rust_bridge._invoke_forge(
        "decl-schema", {"schema_source": str(path), "templates_dir": str(TEMPLATES_DIR)},
        forge_bin_path=rust_bridge.active_forge_bin(),
    )
    return DeclarativeSchema(
        path=path, name=data["name"], default_mode=data["default_mode"], features=data["features"],
        keywords=data["keywords"], surface_to_canonical=data["surface_to_canonical"],
        properties={k: PropertyMacro(v) for k, v in data["properties"].items()},
        expr_macros=tuple(data["expr_macros"]), effect_macros=tuple(data["effect_macros"]),
        own_expr_macros=tuple(data["own_expr_macros"]), own_effect_macros=tuple(data["own_effect_macros"]),
        defaults_forbids=tuple(data["defaults_forbids"]),
        examples=tuple(SchemaExample(**e) for e in data["examples"]),
    )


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
