"""Python adapters for the native declarative DSFL compiler and verifier."""
from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import bmc_compiler as bc
import runner
import rust_bridge
from declarative_schema import (
    CANONICAL_KEYWORDS, DEFAULT_EXPLICIT_MAX_STATES, DeclarativeSchema,
    RENAMEABLE_KEYWORDS, TEMPLATES_DIR, _CLAUSE_KEYWORDS, is_declarative_domain,
    list_declarative_templates, load_declarative_schema, resolve_declarative_schema,
)
from runner import XiryuError, _read_input


@dataclass(frozen=True)
class VarDecl:
    domain_name: str
    xry_name: str
    kind: str  # "state" | "flag" | "var" | "counter" | "int" | "enum" | "record"
    values: tuple = ()  # for state/enum/record: domain strings; for counter/int: tuple(range(lo, hi+1))
    xry_values: tuple = ()  # corresponding xry value names (or ints)
    is_internal: bool = False
    is_container_internal: bool = False
    display_name: str | None = None


@dataclass(frozen=True)
class ActionDef:
    xry_name: str
    label: str
    modified: tuple[str, ...]


@dataclass(frozen=True)
class DeclarativeSpec:
    mode: str
    steps: int
    xry: str
    semantics: dict[str, Any]
    decls: tuple[VarDecl, ...]
    actions: tuple[ActionDef, ...]
    states: tuple[str, ...]
    roles: tuple[str, ...]
    users: tuple[str, ...]
    records: tuple[str, ...]
    used_macros: tuple[str, ...]
    used_expr_macros: tuple[str, ...]
    used_effect_macros: tuple[str, ...]
    forbid_count: int
    eventually_count: int
    always_eventually_count: int


def parse_declarative_spec(
    schema: DeclarativeSchema, text: str, *, base_dir: Path | None = None,
    source_name: str | None = None, disabled_macros: frozenset[str] = frozenset(),
    expr_macro_overrides: dict[str, bool] | None = None,
    disabled_effect_macros: frozenset[str] = frozenset(),
) -> DeclarativeSpec:
    data = rust_bridge.decl_compile_rust(
        schema.path, text, base_dir=base_dir, source_name=source_name,
        disabled_macros=disabled_macros, expr_macro_overrides=expr_macro_overrides,
        disabled_effect_macros=disabled_effect_macros, include_metadata=True,
        forge_bin_path=rust_bridge.active_forge_bin(),
    )
    m = data["metadata"]
    for d in m["decls"]:
        d["values"], d["xry_values"] = tuple(d["values"]), tuple(d["xry_values"])
    return DeclarativeSpec(
        mode=data["mode"], steps=data["steps"], xry=data["xry"], semantics=data["semantics"],
        decls=tuple(VarDecl(**d) for d in m["decls"]), actions=tuple(
            ActionDef(a["xry_name"], a["label"], tuple(a["modified"])) for a in m["actions"]
        ),
        states=tuple(m["states"]), roles=tuple(m["roles"]), users=tuple(m["users"]), records=tuple(m["records"]),
        used_macros=tuple(data["used_macros"]), used_expr_macros=tuple(data["used_expr_macros"]),
        used_effect_macros=tuple(data["used_effect_macros"]), forbid_count=m["forbid_count"],
        eventually_count=m["eventually_count"], always_eventually_count=m["always_eventually_count"],
    )


def emit_xry(spec: DeclarativeSpec) -> str:
    return spec.xry


def build_semantics(spec: DeclarativeSpec) -> dict[str, Any]:
    return spec.semantics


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
) -> runner.VerifyResult:
    import domain_engine

    if math.isnan(reference_timeout) or reference_timeout < 0.0:
        raise XiryuError("--reference-timeout must be a non-negative number (not NaN)")

    forge_bin = rust_bridge.active_forge_bin()
    cadical_path = runner.find_cadical()
    kernel_path = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
    data = rust_bridge.decl_check_rust(
        schema.path,
        spec_text,
        cadical_path,
        kernel_path,
        base_dir=base_dir,
        source_name=source_name,
        auto_steps=auto_steps,
        require_reference=require_reference,
        reference_timeout_s=reference_timeout,
        max_states=max_states,
        disabled_macros=disabled_macros,
        expr_macro_overrides=expr_macro_overrides,
        disabled_effect_macros=disabled_effect_macros,
        include_xry=emit_xry_path is not None,
        forge_bin_path=forge_bin,
    )
    for progress_line in data.get("auto_steps_log", ()):
        print(progress_line, file=sys.stderr)
    if data["status"] == "REJECTED":
        return runner.VerifyResult(
            status="REJECTED",
            mode=data["mode"],
            phase=data["phase"],
            detail=data["detail"],
            steps=data.get("steps"),
        )
    if emit_xry_path is not None and data["status"] in ("VERIFIED", "VIOLATION"):
        try:
            emit_xry_path.parent.mkdir(parents=True, exist_ok=True)
            emit_xry_path.write_text(data["xry"], encoding="utf-8")
        except OSError as e:
            raise XiryuError(f"cannot write --emit-xry {emit_xry_path}: {e.strerror or e}") from e
    return domain_engine.DomainVerifyResult(
        status=data["status"],
        mode=data["mode"],
        phase=data["phase"],
        trace=None,
        loop_start=None,
        detail=data["detail"],
        translator_trace=data["translator_trace"],
        translator_loop_start=data["translator_loop_start"],
        reference_witness=data["reference_witness"],
        witness_title=data["witness_title"],
        assurance=data["assurance"],
        tv_status=data["tv_status"],
        steps=data.get("steps"),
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
