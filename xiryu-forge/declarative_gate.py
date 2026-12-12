"""Declarative DSFL validation gate (`domain check`), scaffolding (`domain init`), and LLM TOML synthesis."""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import bmc_compiler as bc
import domain_tv
import runner
from declarative_parser import parse_declarative_spec
from declarative_schema import (
    DEFAULT_EXPLICIT_MAX_STATES,
    DOMAINS_DIR,
    DeclarativeSpec,
    FORGE_DECLARATIVE_PROMPT_PATH,
    SchemaExample,
    _IDENT_RE,
    _LOWER_DOMAIN_NAME_RE,
    list_declarative_templates,
    load_declarative_schema,
)
from declarative_semantics import (
    _verify_one_declarative,
    build_semantics,
    explore_reachability,
)
from declarative_xry import emit_xry
from runner import XiryuError, _read_input

_REAL_LOAD_SCHEMA = load_declarative_schema
_REAL_VERIFY_ONE = _verify_one_declarative
_REAL_BUILD_SEMANTICS = build_semantics
_REAL_EMIT_XRY = emit_xry
_REAL_VALIDATE_TRANSLATION = domain_tv.validate_translation


def run_declarative_gate(schema_path: Path) -> tuple[bool, dict[str, Any]]:
    """Validate a declarative `.toml` schema, all `[[examples]]`, and custom property macros."""
    if (
        runner._forge_hooks_unpatched()
        and load_declarative_schema is _REAL_LOAD_SCHEMA
        and _verify_one_declarative is _REAL_VERIFY_ONE
        and build_semantics is _REAL_BUILD_SEMANTICS
        and emit_xry is _REAL_EMIT_XRY
        and domain_tv._solve_obligation_ex is domain_tv._REAL_SOLVE_OBLIGATION_EX
        and domain_tv.validate_translation is _REAL_VALIDATE_TRANSLATION
    ):
        import rust_bridge

        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            cadical_path = runner.find_cadical()
            kernel_path = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
            passed, report, logs = rust_bridge.decl_gate_rust(
                schema_path,
                cadical_path,
                kernel_path,
                forge_bin_path=forge_bin,
            )
            for line in logs:
                print(line)
            return passed, report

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
    elif template == "db_migration":
        content = f"""[domain]
name = "{dom_name}"
extends = "db_migration"
description = "Starter zero-downtime database migration DSFL (Expand-Contract & rolling pod cutover)"

[[examples]]
name = "expand_contract_safe"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 4
pool pods 1 {{
  healthy: bool = true
  mode: enum(v1_legacy, v2_new) = v1_legacy
}}
var new_col_present
var old_col_present
init not new_col_present and old_col_present
action expand_col: when not new_col_present set new_col_present
action cutover_pod(p in pods): p.healthy and p.mode == v1_legacy and new_col_present => next(p.mode) == v2_new
action drop_old_col: when old_col_present and new_col_present and all_pods_cutover(pods) clear old_col_present
no_broken_client_io not old_col_present and exists(p in pods: p.healthy and p.mode == v1_legacy)
\"\"\"

[[examples]]
name = "premature_drop_unsafe"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
pool pods 1 {{
  healthy: bool = true
  mode: enum(v1_legacy, v2_new) = v1_legacy
}}
var old_col_present
init old_col_present
action premature_drop: when old_col_present clear old_col_present
no_broken_client_io not old_col_present and exists(p in pods: p.healthy and p.mode == v1_legacy)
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
        llm_cmd = runner.split_llm_cmd(llm_cmd_str)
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
    passed, report = run_declarative_gate(dest)
    _warn_generated_name(name, report.get("domain"), dest)
    return 0 if passed else 1


def _warn_generated_name(name: str, generated: Any, dest: Path) -> None:
    """Issue #75: the gate reports the `[domain] name` the LLM wrote; say so when it is not the CLI NAME."""
    if isinstance(generated, str) and generated != name:
        print(
            f"[domain-forge] WARNING: the generated TOML declares domain name {generated!r}, not the requested "
            f"{name!r}; the gate above checked it under that name (fix `[domain] name` in {dest} or regenerate)"
        )
