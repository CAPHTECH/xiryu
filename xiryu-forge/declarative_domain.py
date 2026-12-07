"""Backward-compatible facade for declarative TOML-based Domain-Specific Formal Languages (DSFLs).

Architecture split across single-responsibility modules:
  - `declarative_schema`: schema/AST dataclasses, constants, discovery, and TOML schema loader.
  - `declarative_expr`: include resolution, expression tokenizer, macro arg validator, and `_ExprParser`.
  - `declarative_parser`: transition/action/directive parser (`parse_declarative_spec`).
  - `declarative_xry`: Path A `.xry` code generator (`emit_xry`), physically isolated from Path B.
  - `declarative_semantics`: Path B `BSemantics` builder (`build_semantics`), explicit BFS, and 1-step DRAT TV pipeline.
  - `declarative_gate`: `run_declarative_gate`, `init_declarative_domain`, and `forge_declarative_domain`.
"""
from __future__ import annotations

from declarative_expr import (
    _ExprParser,
    _RangeError,
    _resolve_includes,
    _strip_line_comment,
    _strip_optional_when,
)
from declarative_gate import (
    _extract_toml_output,
    forge_declarative_domain,
    init_declarative_domain,
    run_declarative_gate,
)
from declarative_parser import parse_declarative_spec
from declarative_schema import (
    ActionDef, ActorEqSlot, BAnd, BConst, BIff, BImp, BNot, BOr, BagDef, BoolExpr, BoolRef,
    CANONICAL_KEYWORDS, DEFAULT_EXPLICIT_MAX_STATES, DEFAULT_FEATURES, DEFAULT_LIMITS, DOMAINS_DIR,
    DeclarativeSchema, DeclarativeSpec, EffectMacro, EnumEq, EnumEqEnum, ExprMacro,
    FORGE_DECLARATIVE_PROMPT_PATH, FairAction, FairExpr, FairImp, IBin, IConst, INeg, IVar,
    IntCmp, IntExpr, PoolDef, PoolFieldDef, PropertyMacro, PropertyParam, QueueDef,
    RENAMEABLE_KEYWORDS, RecEqRec, RecEqUser, RecHasRole, SchemaExample, StateEq, TEMPLATES_DIR,
    TransitionMeta, UnchangedExpr, VarDecl, _BAG_CLAUSE_KEYWORDS, _CLAUSE_KEYWORDS, _IDENT_RE,
    _QUEUE_CLAUSE_KEYWORDS, _RESERVED_BASE, _Tok, _parse_transition_clauses, _spec_err,
    _split_balanced_call, _tokenize_expr, is_declarative_domain, list_declarative_templates,
    load_declarative_schema, resolve_declarative_schema,
)
from declarative_semantics import (
    ReachabilityExploreResult,
    _cross_check_explicit,
    _expr_to_b,
    _verify_one_declarative,
    build_semantics,
    explore_reachability,
    verify_declarative_specs,
)
from declarative_xry import _expr_to_xry, _int_to_xry, emit_xry
from runner import XiryuError

__all__ = [
    "ActionDef", "ActorEqSlot", "BAnd", "BConst", "BIff", "BImp", "BNot", "BOr", "BagDef",
    "BoolExpr", "BoolRef", "CANONICAL_KEYWORDS", "DEFAULT_EXPLICIT_MAX_STATES", "DEFAULT_FEATURES",
    "DEFAULT_LIMITS", "DOMAINS_DIR", "DeclarativeSchema", "DeclarativeSpec", "EffectMacro",
    "EnumEq", "EnumEqEnum", "ExprMacro", "FORGE_DECLARATIVE_PROMPT_PATH", "FairAction", "FairExpr",
    "FairImp", "IBin", "IConst", "INeg", "IVar", "IntCmp", "IntExpr", "PoolDef", "PoolFieldDef",
    "PropertyMacro", "PropertyParam", "QueueDef", "RENAMEABLE_KEYWORDS", "ReachabilityExploreResult",
    "RecEqRec", "RecEqUser", "RecHasRole", "SchemaExample", "StateEq", "TEMPLATES_DIR",
    "TransitionMeta", "UnchangedExpr", "VarDecl", "XiryuError", "_BAG_CLAUSE_KEYWORDS",
    "_CLAUSE_KEYWORDS", "_ExprParser", "_IDENT_RE", "_QUEUE_CLAUSE_KEYWORDS", "_RESERVED_BASE",
    "_RangeError", "_Tok", "_cross_check_explicit", "_expr_to_b", "_expr_to_xry",
    "_extract_toml_output", "_int_to_xry", "_parse_transition_clauses", "_resolve_includes",
    "_spec_err", "_split_balanced_call", "_strip_line_comment", "_strip_optional_when",
    "_tokenize_expr", "_verify_one_declarative", "build_semantics", "emit_xry",
    "explore_reachability", "forge_declarative_domain", "init_declarative_domain",
    "is_declarative_domain", "list_declarative_templates", "load_declarative_schema",
    "parse_declarative_spec", "resolve_declarative_schema", "run_declarative_gate",
    "verify_declarative_specs",
]
