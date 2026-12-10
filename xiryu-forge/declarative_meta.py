"""Domain-level reachability sanity checks and pre-expansion mutation testing for declarative DSFLs.

Supports `xiryu meta --domain <domain> <spec.dsl>`:
1. Base Verification Gate: verifies the unmodified spec with full 1-step DRAT TV and
   explicit cross-checking; refuses to run mutations if the base spec is not VERIFIED.
2. Pre-mutation Reachability Sanity Pass: checks via explicit BFS over Path B `BSemantics`
   that every declared state and action/transition can actually be reached/fired, catching
   localized contradictions (`assume state == s -> false`) that mask dead branches.
3. Domain-Level Pre-Expansion Mutation Operators: mutates resolved `.dsl` lines (including
   `include`d snippets) before `pool`/`queue`/`bag` expansion so parameterized units mutate
   as single logical units while preserving `file:line` labels, `# meta:allow-redundant`
   (conjuncts/constraints), and `# meta:allow-redundant:all` (full guard drops).
4. Parallel Execution & Status Separation: classifies `CAUGHT` (`VIOLATION` on safety
   guards/fairness/config checks), `ASSUME_REQUIRED` (`VIOLATION` on removed
   `assume`/`rule`/`kind="assume"` macro), `SURVIVED` (`VERIFIED`), `REDUNDANT (allowed)`,
   `VACUOUS` (never counted as caught), and `INCONCLUSIVE` (escalated via `--depth` /
   `--auto-steps` in `induction` / `ltl_complete`). Exits `1` by default on any unallowed
   `SURVIVED`, and under `--strict` also exits `1` on reachability warnings, reachability
   budget exceeded, `VACUOUS`, or `INCONCLUSIVE`.
"""
from __future__ import annotations

import concurrent.futures
import os
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import bmc_compiler as bc
import declarative_domain
import domain_engine
import domain_tv
import mutator
import runner
from runner import XiryuError


DEFAULT_REACHABILITY_MAX_STATES = declarative_domain.DEFAULT_EXPLICIT_MAX_STATES
DEFAULT_REACHABILITY_TIMEOUT_S = 30.0
DEFAULT_MUTANT_TIMEOUT_S = 60.0

_CONFIG_FLAG_PREFIXES = (
    "has_",
    "svc_",
    "cfg_",
    "default_deny_",
    "public_",
    "publicly_",
)
_CONFIG_FLAG_SUFFIXES = (
    "_enabled",
    "_encrypted",
    "_auth",
    "_tls",
    "_ssl",
    "_private",
    "_public",
    "_healthy",
    "_exposed",
    "_accessible",
    "_present",
)

_ALLOW_REDUNDANT_ALL_RE = re.compile(r"(?<![A-Za-z0-9_:-])meta:allow-redundant:all(?![A-Za-z0-9_:-])")
_ALLOW_REDUNDANT_RE = re.compile(r"(?<![A-Za-z0-9_:-])meta:allow-redundant(?![A-Za-z0-9_:-])")
_ASSUME_REMOVAL_KINDS = frozenset({"remove_assume", "remove_rule", "remove_assume_macro"})

_REPLICA_EQ_RE = re.compile(
    r"^(cfg_[A-Za-z0-9_]+_(?:replicas|count|min_available|pdb_min_available))\s*==\s*(\d+)$"
)
_MAX_UNAVAIL_EQ_RE = re.compile(r"^(cfg_[A-Za-z0-9_]+_max_unavailable)\s*==\s*(\d+)$")
_BOOL_POS_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)$")
_BOOL_NEG_RE = re.compile(r"^(?:not\s+|!\s*)([A-Za-z_][A-Za-z0-9_]*)$")


@dataclass(frozen=True)
class ReachabilityReport:
    explored_states: int
    truncated: bool
    dead_states: tuple[str, ...]
    dead_actions: tuple[str, ...]


@dataclass(frozen=True)
class MutantCase:
    label: str
    mutated_text: str
    allow_redundant: bool
    kind: str
    assume_target: str = ""


@dataclass(frozen=True)
class MutantOutcome:
    case: MutantCase
    status: str  # "CAUGHT" | "ASSUME_REQUIRED" | "SURVIVED" | "REDUNDANT_ALLOWED" | "VACUOUS" | "INCONCLUSIVE"
    raw_status: str
    detail: str = ""
    violated_properties: tuple[str, ...] = ()


# ------------------------------------------------------------------ Helpers
def _strip_outer_parens(expr: str) -> str:
    return mutator.strip_outer_parens(expr)


def _split_top_level_and(expr: str) -> list[str]:
    return mutator.split_top_level_and(expr)


def _find_clause_spans(body: str, allowed_kws: frozenset[str]) -> list[tuple[int, int, str]]:
    """Mirror `declarative_domain._parse_transition_clauses` span discovery at paren depth 0."""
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
    return spans


def _split_top_level_arrow_imp(text: str) -> int | None:
    """Return index of first `=>` outside parentheses, or None."""
    depth = 0
    i = 0
    while i < len(text) - 1:
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and text[i : i + 2] == "=>":
            return i
        i += 1
    return None


def _is_config_bool_name(name: str, is_included: bool) -> bool:
    if name.startswith(_CONFIG_FLAG_PREFIXES) or name.endswith(_CONFIG_FLAG_SUFFIXES):
        return True
    return is_included


def _parse_allow_redundant_mode(text: str) -> str | None:
    text = text.split("#:", 1)[0]
    if _ALLOW_REDUNDANT_ALL_RE.search(text):
        return "all"
    if _ALLOW_REDUNDANT_RE.search(text):
        return "scoped"
    return None


def _combine_allow_modes(a: str | None, b: str | None) -> str | None:
    if a == "all" or b == "all":
        return "all"
    if a == "scoped" or b == "scoped":
        return "scoped"
    return None


def _allows_mutant_kind(allow_mode: str | None, kind: str) -> bool:
    if allow_mode == "all":
        return True
    if allow_mode == "scoped":
        return kind != "weaken_guard_drop"
    return False


# ------------------------------------------------------------------ Pre-mutation Reachability Pass
def check_reachability(
    decl_spec: declarative_domain.DeclarativeSpec,
    sem: domain_tv.BSemantics,
    *,
    max_states: int = DEFAULT_REACHABILITY_MAX_STATES,
    timeout_s: float = DEFAULT_REACHABILITY_TIMEOUT_S,
) -> ReachabilityReport:
    """Explicit BFS over Path B semantics to detect unreachable states and dead actions."""
    exp_res = declarative_domain.explore_reachability(
        sem,
        max_states=max_states,
        timeout_s=timeout_s,
    )
    if exp_res.truncated:
        return ReachabilityReport(
            explored_states=exp_res.explored_states,
            truncated=True,
            dead_states=(),
            dead_actions=(),
        )

    dead_states: list[str] = []
    if decl_spec.states:
        for s in decl_spec.states:
            if f"st_{s}" not in exp_res.reached_wf_states:
                dead_states.append(s)

    dead_actions: list[str] = []
    check_actions = not (sem.mode == "bmc" and sem.horizon == 0)
    if check_actions:
        for act in decl_spec.actions:
            if act.is_stutter:
                continue
            if act.xry_name not in exp_res.fired_actions:
                dead_actions.append(act.label)

    return ReachabilityReport(
        explored_states=exp_res.explored_states,
        truncated=False,
        dead_states=tuple(dead_states),
        dead_actions=tuple(dead_actions),
    )


_run_reachability_check = check_reachability


# ------------------------------------------------------------------ Mutant Generation
def generate_mutants(
    schema: declarative_domain.DeclarativeSchema,
    decl_spec: declarative_domain.DeclarativeSpec,
    resolved_lines: list[bc.SourceLine],
    *,
    root_source_name: str | None,
) -> list[MutantCase]:
    """Generate domain-level pre-expansion mutants over resolved `.dsl` lines."""
    original_lines = [sl.text for sl in resolved_lines]
    mutants: list[MutantCase] = []
    seen_texts: set[str] = set()

    active_container_kws: frozenset[str] = frozenset(
        (declarative_domain._QUEUE_CLAUSE_KEYWORDS if schema.features.get("queues") else frozenset())
        | (declarative_domain._BAG_CLAUSE_KEYWORDS if schema.features.get("bags") else frozenset())
    )
    apply_kw = schema.keywords.get("apply", "apply")
    extra_clause_kws = {schema.keywords["havoc"]} if "havoc" in schema.keywords else set()
    extra_clause_kws.add(apply_kw)
    allowed_clause_kws = (
        (declarative_domain._CLAUSE_KEYWORDS - {"havoc", "apply"})
        | active_container_kws
        | frozenset(extra_clause_kws)
    )

    def _add_mutant(
        label: str,
        mutated_lines: list[str],
        allow_mode: str | None,
        kind: str,
        *,
        assume_target: str = "",
    ) -> None:
        m_text = "\n".join(mutated_lines) + "\n"
        if m_text in seen_texts:
            return
        seen_texts.add(m_text)
        mutants.append(
            MutantCase(
                label=label,
                mutated_text=m_text,
                allow_redundant=_allows_mutant_kind(allow_mode, kind),
                kind=kind,
                assume_target=assume_target,
            )
        )

    def _replace_line(idx: int, new_line: str) -> list[str]:
        return [*original_lines[:idx], new_line, *original_lines[idx + 1 :]]

    def _delete_line(idx: int) -> list[str]:
        return [*original_lines[:idx], *original_lines[idx + 1 :]]

    def _mutate_clauses_when(
        idx: int,
        loc: str,
        stripped: str,
        line_prefix: str,
        clauses_text: str,
        allow_mode: str | None,
        *,
        is_action: bool,
    ) -> None:
        spans = _find_clause_spans(clauses_text, allowed_clause_kws)
        when_idx = next((k for k, (_s, _e, kw) in enumerate(spans) if kw == "when"), None)
        if when_idx is not None:
            w_start, w_end, _ = spans[when_idx]
            next_start = spans[when_idx + 1][0] if when_idx + 1 < len(spans) else len(clauses_text)
            when_expr = clauses_text[w_end:next_start].strip()
            if when_expr and when_expr != "true":
                # 1. Drop entire `when <expr>` guard
                if is_action and len(spans) == 1:
                    new_clauses = clauses_text[:w_start] + "when true" + clauses_text[next_start:]
                else:
                    before = clauses_text[:w_start].rstrip()
                    after = clauses_text[next_start:].lstrip()
                    new_clauses = f"{before} {after}".strip() if (before and after) else (before or after)
                new_line = f"{line_prefix} {new_clauses}".rstrip() if new_clauses else line_prefix.rstrip()
                _add_mutant(
                    f"{loc}{stripped}  [drop when]",
                    _replace_line(idx, new_line),
                    allow_mode,
                    "weaken_guard_drop",
                )

                # 2. Split top-level `and` conjuncts inside `when`
                conjuncts = _split_top_level_and(when_expr)
                if len(conjuncts) >= 2:
                    for ci, conj in enumerate(conjuncts):
                        kept = " and ".join(c for j, c in enumerate(conjuncts) if j != ci)
                        new_cl = (
                            clauses_text[:w_start]
                            + f"when {kept}"
                            + (" " + clauses_text[next_start:].lstrip() if clauses_text[next_start:].strip() else "")
                        )
                        _add_mutant(
                            f"{loc}{stripped}  [drop guard conjunct: {conj}]",
                            _replace_line(idx, f"{line_prefix} {new_cl}".rstrip()),
                            allow_mode,
                            "weaken_guard_conjunct",
                        )

        # 3. Mutate `apply <effect>(...)` clauses (drop invocation + weaken `expr` guard args)
        for sp_idx, (a_start, a_end, kw) in enumerate(spans):
            if kw != apply_kw:
                continue
            a_next = spans[sp_idx + 1][0] if sp_idx + 1 < len(spans) else len(clauses_text)
            apply_call = clauses_text[a_end:a_next].strip()
            if not apply_call:
                continue
            if is_action and len(spans) == 1:
                dropped_cl = clauses_text[:a_start] + "when true" + clauses_text[a_next:]
            else:
                before_a = clauses_text[:a_start].rstrip()
                after_a = clauses_text[a_next:].lstrip()
                dropped_cl = f"{before_a} {after_a}".strip() if (before_a and after_a) else (before_a or after_a)
            dropped_line = f"{line_prefix} {dropped_cl}".rstrip() if dropped_cl else line_prefix.rstrip()
            _add_mutant(
                f"{loc}{stripped}  [drop {apply_kw}: {apply_call}]",
                _replace_line(idx, dropped_line),
                allow_mode,
                "drop_apply",
            )

            parsed_call = declarative_domain._split_balanced_call(apply_call)
            if parsed_call is not None:
                ef_name, ef_args = parsed_call
                ef_macro = schema.effect_macros.get(ef_name)
                if ef_macro is not None and len(ef_args) == len(ef_macro.params):
                    for pi, param in enumerate(ef_macro.params):
                        if param.kind != "expr":
                            continue
                        ph_tok = f"{{{param.name}}}"
                        in_when = any(
                            ph_tok in cl_s and cl_s.lstrip().startswith("when ")
                            for cl_s in ef_macro.clauses
                        )
                        in_do = any(ph_tok in cl_s and "do " in f" {cl_s}" for cl_s in ef_macro.clauses)
                        if not in_when or in_do:
                            continue
                        e_arg = ef_args[pi].strip()
                        if not e_arg or e_arg == "true":
                            continue
                        true_args = [*ef_args[:pi], "true", *ef_args[pi + 1 :]]
                        true_call = f"{ef_name}({', '.join(true_args)})"
                        new_cl_true = (
                            clauses_text[:a_start]
                            + f"{apply_kw} {true_call}"
                            + (" " + clauses_text[a_next:].lstrip() if clauses_text[a_next:].strip() else "")
                        )
                        _add_mutant(
                            f"{loc}{stripped}  [weaken {apply_kw} guard: {e_arg} -> true]",
                            _replace_line(idx, f"{line_prefix} {new_cl_true}".rstrip()),
                            allow_mode,
                            "weaken_guard_drop",
                        )
                        e_conjs = _split_top_level_and(e_arg)
                        if len(e_conjs) >= 2:
                            for ci, conj in enumerate(e_conjs):
                                kept_e = " and ".join(c for j, c in enumerate(e_conjs) if j != ci)
                                conj_args = [*ef_args[:pi], kept_e, *ef_args[pi + 1 :]]
                                conj_call = f"{ef_name}({', '.join(conj_args)})"
                                new_cl_conj = (
                                    clauses_text[:a_start]
                                    + f"{apply_kw} {conj_call}"
                                    + (" " + clauses_text[a_next:].lstrip() if clauses_text[a_next:].strip() else "")
                                )
                                _add_mutant(
                                    f"{loc}{stripped}  [drop {apply_kw} guard conjunct: {conj}]",
                                    _replace_line(idx, f"{line_prefix} {new_cl_conj}".rstrip()),
                                    allow_mode,
                                    "weaken_guard_conjunct",
                                )

    in_pool_block = False
    pending_allow_mode: str | None = None

    for idx, sl in enumerate(resolved_lines):
        raw = sl.text
        hash_idx = raw.find("#")
        if hash_idx >= 0:
            stripped = raw[:hash_idx].strip()
            comment_part = raw[hash_idx:]
        else:
            stripped = raw.strip()
            comment_part = ""

        if in_pool_block:
            pending_allow_mode = None
            if "}" in stripped:
                in_pool_block = False
            continue

        if not stripped and not comment_part:
            pending_allow_mode = None
            continue
        if not stripped:
            pending_allow_mode = _combine_allow_modes(
                pending_allow_mode, _parse_allow_redundant_mode(comment_part)
            )
            continue

        line_allow_mode = _combine_allow_modes(
            pending_allow_mode, _parse_allow_redundant_mode(comment_part)
        )
        pending_allow_mode = None

        parts = stripped.split(None, 1)
        head = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""
        canon = schema.surface_to_canonical.get(head)

        if canon == "pool":
            if "{" in rest and "}" not in rest.split("{", 1)[1]:
                in_pool_block = True
            continue

        loc = f"{sl.file}:{sl.line_no}: " if sl.file is not None else ""
        is_included = sl.file is not None and sl.file != root_source_name

        # Operator 1: `when` / guard weakening on `transition` and `action`
        if canon == "transition" and ":" in rest and "->" in rest:
            hdr, after_colon = rest.split(":", 1)
            src_part, after_arrow = after_colon.split("->", 1)
            after_toks = after_arrow.strip().split(None, 1)
            if after_toks:
                dst = after_toks[0]
                tail = after_toks[1].strip() if len(after_toks) > 1 else ""
                prefix = f"{head} {hdr.strip()}: {src_part.strip()} -> {dst}"
                if tail == "by" or tail.startswith(("by ", "by\t")):
                    after_by = tail[2:].strip()
                    by_spans = _find_clause_spans(after_by, allowed_clause_kws)
                    if by_spans:
                        clause_pos = by_spans[0][0]
                        role_part = after_by[:clause_pos].strip()
                        clauses_text = after_by[clause_pos:].strip()
                        prefix = f"{prefix} by {role_part}"
                        _mutate_clauses_when(
                            idx, loc, stripped, prefix, clauses_text, line_allow_mode, is_action=False
                        )
                elif tail:
                    _mutate_clauses_when(
                        idx, loc, stripped, prefix, tail, line_allow_mode, is_action=False
                    )
            continue

        if canon == "action" and ":" in rest:
            hdr, body = rest.split(":", 1)
            arrow_pos = _split_top_level_arrow_imp(body)
            if arrow_pos is not None:
                guard_s = body[:arrow_pos].strip()
                eff_s = body[arrow_pos + 2 :].strip()
                if guard_s and guard_s != "true":
                    _add_mutant(
                        f"{loc}{stripped}  [guard -> true]",
                        _replace_line(idx, f"{head} {hdr.strip()}: true => {eff_s}"),
                        line_allow_mode,
                        "weaken_guard_drop",
                    )
                    conjuncts = _split_top_level_and(guard_s)
                    if len(conjuncts) >= 2:
                        for ci, conj in enumerate(conjuncts):
                            kept = " and ".join(c for j, c in enumerate(conjuncts) if j != ci)
                            _add_mutant(
                                f"{loc}{stripped}  [drop guard conjunct: {conj}]",
                                _replace_line(idx, f"{head} {hdr.strip()}: {kept} => {eff_s}"),
                                line_allow_mode,
                                "weaken_guard_conjunct",
                            )
            else:
                clauses_text = body.strip()
                if clauses_text:
                    _mutate_clauses_when(
                        idx,
                        loc,
                        stripped,
                        f"{head} {hdr.strip()}:",
                        clauses_text,
                        line_allow_mode,
                        is_action=True,
                    )
            continue

        # Operator 2: Constraint / fairness clause removal
        is_rule_alias = canon == "rule" or (canon == "assume" and head == "rule")
        if canon in ("deny", "assume", "rule", "fair", "weak_fair", "strong_fair"):
            tag = "rule" if is_rule_alias else canon
            _add_mutant(
                f"{loc}{stripped}  [remove {tag}]",
                _delete_line(idx),
                line_allow_mode,
                f"remove_{tag}",
                assume_target=head if canon in ("assume", "rule") else "",
            )

        if canon is None and head in schema.properties and schema.properties[head].kind == "assume":
            _add_mutant(
                f"{loc}{stripped}  [remove assume macro {head}]",
                _delete_line(idx),
                line_allow_mode,
                "remove_assume_macro",
                assume_target=f"assume macro {head}",
            )
            continue

        # Operator 3: Extracted / included configuration degradation
        if canon in ("assume", "rule", "init") and rest:
            m_pos = _BOOL_POS_RE.fullmatch(rest)
            m_neg = _BOOL_NEG_RE.fullmatch(rest)
            if m_pos or m_neg:
                vname = (m_pos or m_neg).group(1)
                vdecl = decl_spec.decl_by_domain.get(vname)
                if (
                    vdecl is not None
                    and vdecl.kind in ("var", "flag")
                    and not vdecl.is_internal
                    and _is_config_bool_name(vname, is_included)
                ):
                    allow_init_flip = (
                        canon != "init"
                        or vdecl.kind == "var"
                        or not bool(schema.features.get("flags_init_false", True))
                    )
                    if allow_init_flip:
                        flipped = f"{head} not {vname}" if m_pos else f"{head} {vname}"
                        _add_mutant(
                            f"{loc}{stripped}  [flip config: {vname}]",
                            _replace_line(idx, flipped),
                            line_allow_mode,
                            "degrade_config_bool",
                        )
            elif canon in ("assume", "rule"):
                m_rep = _REPLICA_EQ_RE.fullmatch(rest)
                if m_rep:
                    vname, val = m_rep.group(1), int(m_rep.group(2))
                    vdecl = decl_spec.decl_by_domain.get(vname)
                    if (
                        vdecl is not None
                        and vdecl.kind in ("int", "counter")
                        and val >= 1
                        and (val - 1) in vdecl.values
                    ):
                        _add_mutant(
                            f"{loc}{stripped}  [degrade {vname}: {val} -> {val - 1}]",
                            _replace_line(idx, f"{head} {vname} == {val - 1}"),
                            line_allow_mode,
                            "degrade_config_replicas",
                        )
                else:
                    m_unav = _MAX_UNAVAIL_EQ_RE.fullmatch(rest)
                    if m_unav:
                        vname, val = m_unav.group(1), int(m_unav.group(2))
                        vdecl = decl_spec.decl_by_domain.get(vname)
                        if (
                            vdecl is not None
                            and vdecl.kind in ("int", "counter")
                            and (val + 1) in vdecl.values
                        ):
                            _add_mutant(
                                f"{loc}{stripped}  [degrade {vname}: {val} -> {val + 1}]",
                                _replace_line(idx, f"{head} {vname} == {val + 1}"),
                                line_allow_mode,
                                "degrade_config_max_unavailable",
                            )

    return mutants


@dataclass(frozen=True)
class _DeclPropSource:
    entry: mutator.PropertyEntry
    line_idx: int | None
    head: str
    rest: str
    macro_kind: str  # "forbid" | "eventually" | "always_eventually" | "macro_forbid" | "macro_eventually" | "macro_always_eventually"


def _extract_declarative_properties(
    schema: declarative_domain.DeclarativeSchema,
    decl_spec: declarative_domain.DeclarativeSpec,
    resolved_lines: list[bc.SourceLine],
) -> list[_DeclPropSource]:
    """Match `declarative_parser.parse_declarative_spec` property order 1:1."""
    raw_forbids: list[tuple[int, str, str, bool]] = []
    raw_ev: list[tuple[int, str, str, bool]] = []
    raw_ae: list[tuple[int, str, str, bool]] = []
    macro_props: list[tuple[str, int, str, str, bool]] = []

    in_pool = False
    pending_stronger = False
    for idx, sl in enumerate(resolved_lines):
        raw = sl.text
        hash_idx = raw.find("#")
        comment_part = raw[hash_idx:] if hash_idx >= 0 else ""
        stripped = (raw[:hash_idx] if hash_idx >= 0 else raw).strip()
        if in_pool:
            pending_stronger = False
            if "}" in stripped:
                in_pool = False
            continue
        if not stripped and not comment_part:
            pending_stronger = False
            continue
        if not stripped:
            pending_stronger = pending_stronger or mutator.has_allow_stronger(comment_part)
            continue
        allow_s = pending_stronger or mutator.has_allow_stronger(comment_part)
        pending_stronger = False

        parts = stripped.split(None, 1)
        head = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""
        canon = schema.surface_to_canonical.get(head)
        if canon == "pool":
            if "{" in rest and "}" not in rest.split("{", 1)[1]:
                in_pool = True
            continue
        if canon == "forbid":
            raw_forbids.append((idx, head, rest, allow_s))
        elif canon == "eventually":
            raw_ev.append((idx, head, rest, allow_s))
        elif canon == "always_eventually":
            raw_ae.append((idx, head, rest, allow_s))
        elif canon is None and head in schema.properties:
            mk = schema.properties[head].kind
            if mk in ("forbid", "eventually", "always_eventually"):
                macro_props.append((mk, idx, head, rest, allow_s))

    out: list[_DeclPropSource] = []
    f_idx = 0
    if decl_spec.mode in ("bmc", "induction"):
        for d_expr in schema.defaults_forbids:
            out.append(_DeclPropSource(mutator.PropertyEntry(f"F{f_idx + 1}", "forbid", f_idx, f"default {d_expr}", False), None, "", d_expr, "default_forbid"))
            f_idx += 1
    for lidx, head, rest, allow_s in raw_forbids:
        out.append(_DeclPropSource(mutator.PropertyEntry(f"F{f_idx + 1}", "forbid", f_idx, f"{head} {rest}", allow_s), lidx, head, rest, "forbid"))
        f_idx += 1
    for mk, lidx, head, rest, allow_s in macro_props:
        if mk == "forbid":
            out.append(_DeclPropSource(mutator.PropertyEntry(f"F{f_idx + 1}", "forbid", f_idx, f"{head} {rest}".strip(), allow_s), lidx, head, rest, "macro_forbid"))
            f_idx += 1

    e_idx = 0
    for lidx, head, rest, allow_s in raw_ev:
        out.append(_DeclPropSource(mutator.PropertyEntry(f"E{e_idx + 1}", "eventually", e_idx, f"{head} {rest}", allow_s), lidx, head, rest, "eventually"))
        e_idx += 1
    for mk, lidx, head, rest, allow_s in macro_props:
        if mk == "eventually":
            out.append(_DeclPropSource(mutator.PropertyEntry(f"E{e_idx + 1}", "eventually", e_idx, f"{head} {rest}".strip(), allow_s), lidx, head, rest, "macro_eventually"))
            e_idx += 1

    ae_idx = 0
    for lidx, head, rest, allow_s in raw_ae:
        out.append(_DeclPropSource(mutator.PropertyEntry(f"AE{ae_idx + 1}", "always_eventually", ae_idx, f"{head} {rest}", allow_s), lidx, head, rest, "always_eventually"))
        ae_idx += 1
    for mk, lidx, head, rest, allow_s in macro_props:
        if mk == "always_eventually":
            out.append(_DeclPropSource(mutator.PropertyEntry(f"AE{ae_idx + 1}", "always_eventually", ae_idx, f"{head} {rest}".strip(), allow_s), lidx, head, rest, "macro_always_eventually"))
            ae_idx += 1
    return out


def generate_property_strengthening_mutants(
    schema: declarative_domain.DeclarativeSchema,
    decl_spec: declarative_domain.DeclarativeSpec,
    resolved_lines: list[bc.SourceLine],
    prop_sources: list[_DeclPropSource],
) -> list[tuple[_DeclPropSource, str, str, MutantCase]]:
    """Generate `(prop_source, prop_kind, check_label, MutantCase)` for Phase 1."""
    original_lines = [sl.text for sl in resolved_lines]
    int_domains = {
        vd.domain_name: vd.values
        for vd in decl_spec.decls
        if vd.kind in ("int", "counter") and not vd.is_internal
    }
    cases: list[tuple[_DeclPropSource, str, str, MutantCase]] = []
    seen_texts: set[str] = set()

    def _add(ps: _DeclPropSource, kind: str, lbl: str, new_line: str) -> None:
        assert ps.line_idx is not None
        m_text = "\n".join([*original_lines[: ps.line_idx], new_line, *original_lines[ps.line_idx + 1 :]]) + "\n"
        if m_text in seen_texts:
            return
        seen_texts.add(m_text)
        cases.append((
            ps,
            kind,
            lbl,
            MutantCase(label=lbl, mutated_text=m_text, allow_redundant=ps.entry.allow_stronger, kind=kind),
        ))

    for ps in prop_sources:
        if ps.line_idx is None:
            continue
        ent = ps.entry
        if ps.macro_kind == "forbid":
            conjs = mutator.split_top_level_and(ps.rest)
            if len(conjs) >= 2:
                for c in conjs:
                    _add(ps, "conjunct_split", f"{ent.id} ({ent.label}) [strengthen conjunct: {ps.head} {c}]", f"{ps.head} {c}")
            for desc, mut_e in mutator.strengthen_int_comparisons(ps.rest, int_domains, is_invariant=False):
                _add(ps, "int_boundary", f"{ent.id} ({ent.label}) [{desc}]", f"{ps.head} {mut_e}")
        elif ps.macro_kind == "macro_forbid":
            macro = schema.properties[ps.head]
            if macro.optional_when:
                body_main, when_str = declarative_domain._strip_optional_when(ps.rest)
                tail_when = "" if when_str == "true" else f" when {when_str}"
                if when_str != "true":
                    _add(ps, "drop_when", f"{ent.id} ({ent.label}) [drop when]", f"{ps.head} {body_main}".strip())
                    w_conjs = mutator.split_top_level_and(when_str)
                    if len(w_conjs) >= 2:
                        for ci, wc in enumerate(w_conjs):
                            kept = " and ".join(c for j, c in enumerate(w_conjs) if j != ci)
                            _add(ps, "conjunct_split", f"{ent.id} ({ent.label}) [drop when conjunct: {wc}]", f"{ps.head} {body_main} when {kept}")
                    for desc, mut_w in mutator.strengthen_int_comparisons(when_str, int_domains, is_invariant=False):
                        _add(ps, "int_boundary", f"{ent.id} ({ent.label}) [{desc}]", f"{ps.head} {body_main} when {mut_w}")
            else:
                body_main = ps.rest
                tail_when = ""
            if len(macro.params) == 1 and macro.params[0].kind == "expr":
                pname = macro.params[0].name
                expr_tpl = macro.expr.strip()
                if expr_tpl in (f"{{{pname}}}", f"({{{pname}}})", f"({{{pname}}}) and ({{when}})"):
                    conjs = mutator.split_top_level_and(body_main)
                    if len(conjs) >= 2:
                        for c in conjs:
                            _add(ps, "conjunct_split", f"{ent.id} ({ent.label}) [strengthen conjunct: {ps.head} {c}{tail_when}]", f"{ps.head} {c}{tail_when}")
                    for desc, mut_e in mutator.strengthen_int_comparisons(body_main, int_domains, is_invariant=False):
                        _add(ps, "int_boundary", f"{ent.id} ({ent.label}) [{desc}]", f"{ps.head} {mut_e}{tail_when}")
                elif expr_tpl in (f"not ({{{pname}}})", f"(not ({{{pname}}})) and ({{when}})"):
                    imp = mutator.split_top_level_imp(body_main)
                    if imp is not None:
                        lhs_p, rhs_q = imp
                        _add(ps, "invariant_split", f"{ent.id} ({ent.label}) [check antecedent reachable: {lhs_p}]", f"{ps.head} not ({lhs_p}){tail_when}")
                        _add(ps, "invariant_split", f"{ent.id} ({ent.label}) [strengthen to: {ps.head} {rhs_q}{tail_when}]", f"{ps.head} {rhs_q}{tail_when}")
                    else:
                        neg_inner = mutator.extract_negated_group(body_main)
                        if neg_inner is not None:
                            conjs = mutator.split_top_level_and(neg_inner)
                            if len(conjs) >= 2:
                                for c in conjs:
                                    _add(ps, "conjunct_split", f"{ent.id} ({ent.label}) [strengthen conjunct: {ps.head} not ({c}){tail_when}]", f"{ps.head} not ({c}){tail_when}")
                    for desc, mut_e in mutator.strengthen_int_comparisons(body_main, int_domains, is_invariant=True):
                        _add(ps, "int_boundary", f"{ent.id} ({ent.label}) [{desc}]", f"{ps.head} {mut_e}{tail_when}")
        elif ps.macro_kind == "always_eventually":
            imp = mutator.split_top_level_imp(ps.rest)
            if imp is not None:
                t_conjs = mutator.split_top_level_and(imp[0])
                if len(t_conjs) >= 2:
                    for ci, tc in enumerate(t_conjs):
                        kept = " and ".join(c for j, c in enumerate(t_conjs) if j != ci)
                        _add(ps, "trigger_weaken", f"{ent.id} ({ent.label}) [drop trigger conjunct: {tc}]", f"{ps.head} {kept} -> {imp[1]}")
        elif ps.macro_kind == "macro_always_eventually":
            macro = schema.properties[ps.head]
            body_main = ps.rest
            tail_when = ""
            if macro.optional_when:
                body_main, w_s = declarative_domain._strip_optional_when(ps.rest)
                if w_s != "true":
                    tail_when = f" when {w_s}"
            if len(macro.params) == 2 and macro.params[0].kind == "expr":
                arrow = mutator.split_top_level_imp(body_main)
                if arrow is not None:
                    t_conjs = mutator.split_top_level_and(arrow[0])
                    if len(t_conjs) >= 2:
                        for ci, tc in enumerate(t_conjs):
                            kept = " and ".join(c for j, c in enumerate(t_conjs) if j != ci)
                            _add(ps, "trigger_weaken", f"{ent.id} ({ent.label}) [drop trigger conjunct: {tc}]", f"{ps.head} {kept} -> {arrow[1]}{tail_when}")
    return cases


def generate_liveness_support_mutants(
    schema: declarative_domain.DeclarativeSchema,
    resolved_lines: list[bc.SourceLine],
    *,
    root_source_name: str | None,
) -> list[MutantCase]:
    """Disable each transition/action guard (`false`) to detect liveness-essential transitions."""
    original_lines = [sl.text for sl in resolved_lines]
    mutants: list[MutantCase] = []
    seen_texts: set[str] = set()
    allowed_clause_kws = declarative_domain._CLAUSE_KEYWORDS | {schema.keywords.get("apply", "apply")}
    in_pool = False
    pending_allow: str | None = None

    for idx, sl in enumerate(resolved_lines):
        raw = sl.text
        hash_idx = raw.find("#")
        stripped = (raw[:hash_idx] if hash_idx >= 0 else raw).strip()
        comment_part = raw[hash_idx:] if hash_idx >= 0 else ""
        if in_pool:
            pending_allow = None
            if "}" in stripped:
                in_pool = False
            continue
        if not stripped and not comment_part:
            pending_allow = None
            continue
        if not stripped:
            pending_allow = _combine_allow_modes(pending_allow, _parse_allow_redundant_mode(comment_part))
            continue
        allow_mode = _combine_allow_modes(pending_allow, _parse_allow_redundant_mode(comment_part))
        pending_allow = None

        parts = stripped.split(None, 1)
        head = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""
        canon = schema.surface_to_canonical.get(head)
        if canon == "pool":
            if "{" in rest and "}" not in rest.split("{", 1)[1]:
                in_pool = True
            continue
        loc = f"{sl.file}:{sl.line_no}: " if sl.file is not None else ""
        is_allowed = _allows_mutant_kind(allow_mode, "disable_transition")

        def _push(lbl: str, new_line: str) -> None:
            m_text = "\n".join([*original_lines[:idx], new_line, *original_lines[idx + 1 :]]) + "\n"
            if m_text in seen_texts:
                return
            seen_texts.add(m_text)
            mutants.append(MutantCase(label=lbl, mutated_text=m_text, allow_redundant=is_allowed, kind="disable_transition"))

        if canon == "transition" and ":" in rest and "->" in rest:
            hdr, after_colon = rest.split(":", 1)
            src_part, after_arrow = after_colon.split("->", 1)
            after_toks = after_arrow.strip().split(None, 1)
            if not after_toks:
                continue
            dst = after_toks[0]
            tail = after_toks[1].strip() if len(after_toks) > 1 else ""
            prefix = f"{head} {hdr.strip()}: {src_part.strip()} -> {dst}"
            clauses_text = tail
            if tail == "by" or tail.startswith(("by ", "by\t")):
                after_by = tail[2:].strip()
                by_spans = _find_clause_spans(after_by, allowed_clause_kws)
                if by_spans:
                    clause_pos = by_spans[0][0]
                    prefix = f"{prefix} by {after_by[:clause_pos].strip()}"
                    clauses_text = after_by[clause_pos:].strip()
                else:
                    prefix = f"{prefix} by {after_by}"
                    clauses_text = ""
            spans = _find_clause_spans(clauses_text, allowed_clause_kws)
            when_idx = next((k for k, (_s, _e, kw) in enumerate(spans) if kw == "when"), None)
            if when_idx is not None:
                ws, we, _ = spans[when_idx]
                nx = spans[when_idx + 1][0] if when_idx + 1 < len(spans) else len(clauses_text)
                if clauses_text[we:nx].strip() == "false":
                    continue
                new_cl = (clauses_text[:ws] + "when false " + clauses_text[nx:].lstrip()).strip()
                _push(f"{loc}{stripped}  [disable transition]", f"{prefix} {new_cl}")
            else:
                new_line = f"{prefix} when false" + (f" {clauses_text}" if clauses_text else "")
                _push(f"{loc}{stripped}  [disable transition]", new_line)
        elif canon == "action" and ":" in rest:
            hdr, body = rest.split(":", 1)
            arrow_pos = _split_top_level_arrow_imp(body)
            if arrow_pos is not None:
                guard_s = body[:arrow_pos].strip()
                eff_s = body[arrow_pos + 2 :].strip()
                if guard_s != "false":
                    _push(f"{loc}{stripped}  [guard -> false]", f"{head} {hdr.strip()}: false => {eff_s}")
    return mutants


# ------------------------------------------------------------------ Mutant Evaluation
def _verify_single_mutant(
    schema: declarative_domain.DeclarativeSchema,
    case: MutantCase,
    *,
    source_name: str,
    escalate_bound: int | None,
    verify_tv: bool,
    prop_entries: list[mutator.PropertyEntry] | None = None,
    reference_timeout: float = DEFAULT_MUTANT_TIMEOUT_S,
    max_states: int = declarative_domain.DEFAULT_EXPLICIT_MAX_STATES,
) -> MutantOutcome:
    try:
        decl_spec = declarative_domain.parse_declarative_spec(
            schema,
            case.mutated_text,
            base_dir=None,
            source_name=source_name,
        )
    except bc.XrySpecError as e:
        return MutantOutcome(
            case=case,
            status="INCONCLUSIVE",
            raw_status=f"SPEC ERROR: {e}",
        )

    xry_text = declarative_domain.emit_xry(decl_spec)
    parsed_xry = bc.parse_spec(xry_text)
    sem_obj = declarative_domain.build_semantics(decl_spec)
    sem_base = domain_tv.parse_semantics(sem_obj)

    if verify_tv:
        tv = domain_tv.validate_translation(sem_base, parsed_xry)
        if tv.status == domain_tv.TV_FAIL:
            raise domain_engine.DomainMismatchError(
                f"DOMAIN MISMATCH: 1-step translation validation failed on mutant "
                f"{case.label!r} (declarative domain '{schema.name}'): {tv.reason}"
            )
        if tv.status != domain_tv.TV_PASS:
            raise XiryuError(
                f"translation validation did not complete on mutant {case.label!r}: {tv.reason}"
            )

    if escalate_bound is not None and decl_spec.mode in ("induction", "ltl_complete"):
        start_st = max(decl_spec.steps, 1 if decl_spec.mode == "ltl_complete" else 0)
        end_st = max(start_st, escalate_bound)
        pipe_res: runner.VerifyResult | None = None
        final_steps = start_st
        for cur in range(start_st, end_st + 1):
            final_steps = cur
            pipe_res = runner.verify_spec(replace(parsed_xry, steps=cur))
            if (
                pipe_res.status == "INCONCLUSIVE"
                or (pipe_res.status == "VACUOUS" and pipe_res.phase == "fair_run")
            ) and cur < end_st:
                continue
            break
        assert pipe_res is not None
    else:
        pipe_res = runner.verify_spec(parsed_xry)
        final_steps = decl_spec.steps

    if pipe_res.status == "REJECTED":
        return MutantOutcome(case=case, status="INCONCLUSIVE", raw_status="REJECTED", detail=pipe_res.detail)

    sem_final = replace(sem_base, horizon=final_steps)
    exp, mismatch = declarative_domain._cross_check_explicit(
        pipe_res, sem_final, final_steps, max_states, reference_timeout
    )
    if mismatch is not None:
        raise domain_engine.DomainMismatchError(
            f"DOMAIN MISMATCH on mutant {case.label!r} (declarative domain '{schema.name}'): {mismatch}"
        )

    hint = ""
    if decl_spec.mode == "ltl" and exp is not None and exp.status == "VIOLATION" and pipe_res.status == "VERIFIED":
        raw_status = "INCONCLUSIVE"
        hint = "bounded LTL verified within steps, but explicit search found violation beyond bound"
    else:
        raw_status = pipe_res.status
        if (
            raw_status == "INCONCLUSIVE"
            and decl_spec.mode == "induction"
            and exp is not None
            and exp.status == "VIOLATION"
            and exp.depth is not None
        ):
            hint = f"explicit search saw violation at depth {exp.depth}; try --depth {exp.depth}"

    vprops: tuple[str, ...] = ()
    if raw_status == "VIOLATION":
        if prop_entries:
            vprops = tuple(
                mutator.identify_violated_properties(parsed_xry, prop_entries, pipe_res.trace, pipe_res.loop_start)
            )
        status = "ASSUME_REQUIRED" if case.kind in _ASSUME_REMOVAL_KINDS else "CAUGHT"
    elif raw_status == "VERIFIED":
        status = "REDUNDANT_ALLOWED" if case.allow_redundant else "SURVIVED"
    elif raw_status == "VACUOUS":
        status = "VACUOUS"
    else:
        status = "INCONCLUSIVE"

    return MutantOutcome(case=case, status=status, raw_status=raw_status, detail=hint, violated_properties=vprops)


def _eval_mutants_parallel(
    schema: declarative_domain.DeclarativeSchema,
    mutants: list[MutantCase],
    *,
    source_name: str,
    escalate_bound: int | None,
    verify_tv: bool,
    jobs: int | None,
    prop_entries: list[mutator.PropertyEntry] | None = None,
) -> list[MutantOutcome]:
    if not mutants:
        return []
    worker_count = jobs if jobs is not None else min(len(mutants), max(1, min(4, os.cpu_count() or 1)))
    worker_count = max(1, min(worker_count, len(mutants)))
    old_limit = sys.getrecursionlimit()
    if old_limit < 2000:
        sys.setrecursionlimit(2000)
    try:
        if worker_count == 1:
            return [
                _verify_single_mutant(
                    schema,
                    m,
                    source_name=source_name,
                    escalate_bound=escalate_bound,
                    verify_tv=verify_tv,
                    prop_entries=prop_entries,
                )
                for m in mutants
            ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
            futs = [
                pool.submit(
                    _verify_single_mutant,
                    schema,
                    m,
                    source_name=source_name,
                    escalate_bound=escalate_bound,
                    verify_tv=verify_tv,
                    prop_entries=prop_entries,
                )
                for m in mutants
            ]
            return [f.result() for f in futs]
    finally:
        if old_limit < 2000:
            sys.setrecursionlimit(old_limit)


# ------------------------------------------------------------------ Public Entry Point
def run_declarative_meta(
    spec_path: Path,
    domain: str,
    *,
    depth: int | None = None,
    auto_steps: int | None = None,
    jobs: int | None = None,
    strict: bool = False,
    verify_mutants_tv: bool = False,
    no_reachability: bool = False,
    check_properties: bool = False,
    traceability: bool = False,
    json_out: Path | None = None,
    check_liveness_support: bool = False,
    check_reachability: bool = False,
) -> int:
    """Run base verification gate, reachability sanity pass, and parallel domain-level mutation testing."""
    if depth is not None and depth < 0:
        raise XiryuError("--depth must be a non-negative integer")
    if auto_steps is not None and auto_steps < 0:
        raise XiryuError("--auto-steps must be a non-negative integer")
    if depth is not None and auto_steps is not None:
        raise XiryuError("cannot combine --depth and --auto-steps")
    if jobs is not None and jobs < 1:
        raise XiryuError("--jobs must be >= 1")
    if check_reachability and no_reachability:
        raise XiryuError("cannot combine --check-reachability and --no-reachability")

    schema = declarative_domain.resolve_declarative_schema(domain, "meta --domain")
    text = runner._read_input(spec_path)
    base_dir, source_name = runner.include_base(spec_path)
    if source_name is None:
        source_name = str(spec_path)

    if (
        runner._forge_hooks_unpatched()
        and declarative_domain._verify_one_declarative is _REAL_VERIFY_ONE_DECL
        and declarative_domain.parse_declarative_spec is _REAL_PARSE_DECL_SPEC
        and declarative_domain.emit_xry is _REAL_EMIT_XRY
        and declarative_domain.build_semantics is _REAL_BUILD_SEMANTICS
        and declarative_domain._cross_check_explicit is _REAL_CROSS_CHECK_EXPLICIT
        and declarative_domain.explore_reachability is _REAL_EXPLORE_REACHABILITY
        and domain_tv._solve_obligation_ex is domain_tv._REAL_SOLVE_OBLIGATION_EX
        and domain_tv.validate_translation is _REAL_VALIDATE_TRANSLATION
        and _run_reachability_check is _REAL_CHECK_REACHABILITY
        and generate_mutants is _REAL_GENERATE_MUTANTS
        and generate_property_strengthening_mutants is _REAL_GEN_PROP_MUTANTS
        and generate_liveness_support_mutants is _REAL_GEN_LIVENESS_MUTANTS
        and _verify_single_mutant is _REAL_VERIFY_SINGLE_MUTANT
        and _eval_mutants_parallel is _REAL_EVAL_MUTANTS_PARALLEL
        and _extract_declarative_properties is _REAL_EXTRACT_DECL_PROPS
        and mutator.identify_violated_properties is _REAL_IDENTIFY_VIOLATED
        and mutator.strengthen_int_comparisons is _REAL_STRENGTHEN_INT
        and mutator.format_traceability_lines is _REAL_FORMAT_TRACE
        and mutator.write_json_report is _REAL_WRITE_JSON
    ):
        import rust_bridge

        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            cadical_path = runner.find_cadical()
            kernel_path = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
            data = rust_bridge.decl_meta_rust(
                schema.path,
                text,
                cadical_path,
                kernel_path,
                base_dir=base_dir,
                source_name=source_name,
                depth=depth,
                auto_steps=auto_steps,
                jobs=jobs,
                strict=strict,
                verify_mutants_tv=verify_mutants_tv,
                no_reachability=no_reachability,
                check_properties=check_properties,
                traceability=traceability,
                include_json_report=json_out is not None,
                check_liveness_support=check_liveness_support,
                check_reachability=bool(check_reachability),
                reachability_max_states=DEFAULT_REACHABILITY_MAX_STATES,
                reachability_timeout_s=DEFAULT_REACHABILITY_TIMEOUT_S,
                mutant_timeout_s=DEFAULT_MUTANT_TIMEOUT_S,
                forge_bin_path=forge_bin,
            )
            for sln in data.get("stderr_logs", ()):
                print(sln, file=sys.stderr)
            for ln in data.get("logs", ()):
                print(ln)
            jrep = data.get("json_report")
            if json_out is not None and jrep is not None:
                mutator.write_json_report(json_out, jrep)
            return int(data["exit_code"])

    # Resolve includes & parse once to validate and capture exact source snapshot
    resolved_lines = declarative_domain._resolve_includes(
        text,
        schema.keywords["include"],
        bool(schema.features["includes"]),
        base_dir,
        source_name,
    )
    snapshot_text = "\n".join(sl.text for sl in resolved_lines) + "\n"
    decl_spec = declarative_domain.parse_declarative_spec(
        schema,
        snapshot_text,
        base_dir=None,
        source_name=source_name,
    )
    if check_liveness_support and decl_spec.mode not in ("ltl", "ltl_complete"):
        raise XiryuError("--check-liveness-support requires mode ltl or ltl_complete")

    base_auto_steps = auto_steps
    if base_auto_steps is None and depth is not None and decl_spec.mode in ("induction", "ltl_complete"):
        start_st = max(decl_spec.steps, 1 if decl_spec.mode == "ltl_complete" else 0)
        if depth >= start_st:
            base_auto_steps = depth

    # 1. Base Verification Gate (full 1-step DRAT TV + explicit cross-check)
    base_res = declarative_domain._verify_one_declarative(
        schema,
        snapshot_text,
        base_dir=None,
        source_name=source_name,
        emit_xry_path=None,
        auto_steps=base_auto_steps,
        require_reference=False,
        reference_timeout=60.0,
        max_states=declarative_domain.DEFAULT_EXPLICIT_MAX_STATES,
    )
    print(f"[meta] Domain: {schema.name} ({schema.path})")
    base_suffix = f" ({base_res.detail})" if base_res.detail else ""
    print(f"[meta] Base spec: {base_res.status}{base_suffix}")
    if base_res.status != "VERIFIED":
        print("[meta] FAIL: Base spec must be VERIFIED before meta-check.")
        return runner.CHECK_EXIT_CODES.get(base_res.status, 1)

    # 2. Pre-mutation Reachability Sanity Pass
    reach_warnings = 0
    reachability_over_budget = False
    if no_reachability:
        print("[meta] Reachability: skipped (--no-reachability)")
    else:
        sem_base = domain_tv.parse_semantics(declarative_domain.build_semantics(decl_spec))
        reach = _run_reachability_check(
            decl_spec,
            sem_base,
            max_states=DEFAULT_REACHABILITY_MAX_STATES,
        )
        if reach.truncated:
            reachability_over_budget = True
            if strict:
                print(
                    f"[meta] FAIL: Reachability truncated after {reach.explored_states} states "
                    "(explicit budget exceeded under --strict)"
                )
            else:
                print(
                    f"[meta] Reachability: truncated after {reach.explored_states} states "
                    "(explicit budget exceeded; skipping unverified dead-state/action warnings)"
                )
        elif reach.dead_states or reach.dead_actions:
            reach_warnings = len(reach.dead_states) + len(reach.dead_actions)
            print("[meta] Reachability warnings:")
            prefix = "FAIL" if strict else "WARN"
            if decl_spec.mode == "bmc":
                for st_name in reach.dead_states:
                    print(
                        f"[meta]   {prefix}: DEAD STATE (within {decl_spec.steps} steps): "
                        f"{st_name} not reached within BMC bound"
                    )
                for act_label in reach.dead_actions:
                    print(
                        f"[meta]   {prefix}: DEAD ACTION (within {decl_spec.steps} steps): "
                        f"{act_label} never fires within BMC bound"
                    )
            else:
                for st_name in reach.dead_states:
                    print(f"[meta]   {prefix}: DEAD STATE: {st_name} is unreachable")
                for act_label in reach.dead_actions:
                    print(f"[meta]   {prefix}: DEAD ACTION: {act_label} can never fire")
        else:
            st_count = len(decl_spec.states)
            act_count = sum(1 for a in decl_spec.actions if not a.is_stutter)
            print(
                f"[meta] Reachability: {reach.explored_states} state(s) explored; "
                f"all {st_count} declared state(s) and {act_count} action(s) reachable"
            )

    # 3. Generate Domain-Level Pre-Expansion Mutants & Property Metadata
    prop_sources = _extract_declarative_properties(schema, decl_spec, resolved_lines)
    prop_entries = [ps.entry for ps in prop_sources]
    track_props = prop_entries if (traceability or json_out is not None) else None

    mutants = generate_mutants(
        schema,
        decl_spec,
        resolved_lines,
        root_source_name=source_name,
    )
    if not mutants and not (check_properties or check_liveness_support):
        print(
            "[meta] FAIL: no mutants generated (no when / guard / apply / assume / rule / deny / fair clauses); "
            "nothing was shown to matter."
        )
        return 1

    # 4. Parallel Execution of Mutants
    escalate_bound = auto_steps if auto_steps is not None else depth
    outcomes = _eval_mutants_parallel(
        schema,
        mutants,
        source_name=source_name,
        escalate_bound=escalate_bound,
        verify_tv=verify_mutants_tv,
        jobs=jobs,
        prop_entries=track_props,
    )

    caught = 0
    assume_required = 0
    survived = 0
    redundant_allowed = 0
    vacuous = 0
    inconclusive = 0

    weakening_rows: list[dict[str, Any]] = []
    for out in outcomes:
        lbl = domain_tv.printable(out.case.label)
        weakening_rows.append({
            "label": lbl,
            "kind": out.case.kind,
            "status": out.status,
            "raw_status": out.raw_status,
            "violated_properties": list(out.violated_properties),
        })
        if out.status == "CAUGHT":
            caught += 1
            print(f"[meta] PASS (caught): '{lbl}'")
        elif out.status == "ASSUME_REQUIRED":
            assume_required += 1
            what = domain_tv.printable(out.case.assume_target or "assume")
            print(
                f"[meta] ASSUME-REQUIRED (review: removing '{what}' exposes VIOLATION "
                f"— verify assumption holds in reality): '{lbl}'"
            )
        elif out.status == "REDUNDANT_ALLOWED":
            redundant_allowed += 1
            print(f"[meta] REDUNDANT (allowed): '{lbl}'")
        elif out.status == "SURVIVED":
            survived += 1
            tag = "FAIL" if strict else "WARN"
            print(f"[meta] {tag} (survived -> VERIFIED): '{lbl}'")
        elif out.status == "VACUOUS":
            vacuous += 1
            print(f"[meta] VACUOUS (not counted as caught): '{lbl}'")
        else:
            inconclusive += 1
            extra = f"; {out.detail}" if out.detail else ""
            print(f"[meta] INCONCLUSIVE (mutant -> {out.raw_status}; not counted as caught{extra}): '{lbl}'")

    over_budget_suffix = " reachability_over_budget=1" if reachability_over_budget else ""
    print(
        f"[meta] Summary: total={len(outcomes)} caught={caught} assume_required={assume_required} "
        f"survived={survived} redundant_allowed={redundant_allowed} vacuous={vacuous} "
        f"inconclusive={inconclusive} reachability_warnings={reach_warnings}{over_budget_suffix}"
    )

    # Phase 1: Property strengthening & antecedent vacuity checks (opt-in)
    strengthening_rows: list[mutator.PropertyCheckOutcome] = []
    prop_failures = 0
    if check_properties:
        base_xry_spec = bc.parse_spec(declarative_domain.emit_xry(decl_spec))
        print("[meta] Property strengthening:")
        for ps in prop_sources:
            if ps.entry.kind != "always_eventually":
                continue
            trig_ast, _ = base_xry_spec.always_eventuallies[ps.entry.index]
            ant_st, ant_raw = mutator.check_antecedent_reachability(
                base_xry_spec, trig_ast, depth=escalate_bound
            )
            plbl = domain_tv.printable(f"{ps.entry.id}: {ps.entry.label} [antecedent]")
            if ant_st == "REACHABLE":
                print(f"[meta]   PASS (property non-trivial): '{plbl}'")
            elif ps.entry.allow_stronger:
                print(f"[meta]   STRONGER (allowed): '{plbl}'")
                ant_st = "STRONGER_ALLOWED"
            elif ant_st == "ANTECEDENT_FAILURE":
                tag = "FAIL" if strict else "WARN"
                print(f"[meta]   {tag} (antecedent failure -> unreachable trigger): '{plbl}'")
                prop_failures += 1
            else:
                tag = "FAIL" if strict else "WARN"
                print(f"[meta]   {tag} (antecedent -> {ant_raw}): '{plbl}'")
                prop_failures += 1
            strengthening_rows.append(
                mutator.PropertyCheckOutcome(
                    ps.entry.id, plbl, "antecedent_reachability", ant_st, ant_raw, ps.entry.allow_stronger
                )
            )

        prop_mut_specs = generate_property_strengthening_mutants(schema, decl_spec, resolved_lines, prop_sources)
        prop_outcomes = _eval_mutants_parallel(
            schema,
            [mc for _, _, _, mc in prop_mut_specs],
            source_name=source_name,
            escalate_bound=escalate_bound,
            verify_tv=verify_mutants_tv,
            jobs=jobs,
        )
        for (ps, pkind, lbl, _mc), pout in zip(prop_mut_specs, prop_outcomes):
            plbl = domain_tv.printable(lbl)
            if pout.raw_status == "VIOLATION":
                p_st = "NON_TRIVIAL"
                print(f"[meta]   PASS (property non-trivial): '{plbl}'")
            elif pout.raw_status == "VERIFIED":
                if ps.entry.allow_stronger:
                    p_st = "STRONGER_ALLOWED"
                    print(f"[meta]   STRONGER (allowed): '{plbl}'")
                else:
                    p_st = "STRENGTHENED_SURVIVED"
                    tag = "FAIL" if strict else "WARN"
                    print(f"[meta]   {tag} (strengthened -> VERIFIED; vacuity risk): '{plbl}'")
                    prop_failures += 1
            else:
                p_st = "INCONCLUSIVE"
                tag = "FAIL" if strict else "WARN"
                print(f"[meta]   {tag} (strengthened -> {pout.raw_status}): '{plbl}'")
                prop_failures += 1
            strengthening_rows.append(
                mutator.PropertyCheckOutcome(ps.entry.id, plbl, pkind, p_st, pout.raw_status, ps.entry.allow_stronger)
            )
        if not strengthening_rows:
            print("[meta]   (no strengthenable property clauses found)")

    # Phase 3A: LTL liveness-support transition checks (opt-in)
    liveness_rows: list[dict[str, Any]] = []
    liveness_failures = 0
    if check_liveness_support:
        print("[meta] Liveness support:")
        l_muts = generate_liveness_support_mutants(schema, resolved_lines, root_source_name=source_name)
        l_outcomes = _eval_mutants_parallel(
            schema,
            l_muts,
            source_name=source_name,
            escalate_bound=escalate_bound,
            verify_tv=verify_mutants_tv,
            jobs=jobs,
            prop_entries=track_props,
        )
        ae_prop_sources = [ps for ps in prop_sources if ps.entry.kind == "always_eventually"]
        base_reachable_ae: list[mutator.PropertyEntry] | None = None

        def _get_base_reachable_ae() -> list[mutator.PropertyEntry]:
            nonlocal base_reachable_ae
            if base_reachable_ae is None:
                base_xry = bc.parse_spec(declarative_domain.emit_xry(decl_spec))
                base_reachable_ae = []
                for ps_ae in ae_prop_sources:
                    trig_ast, _ = base_xry.always_eventuallies[ps_ae.entry.index]
                    ant_st, _ = mutator.check_antecedent_reachability(
                        base_xry, trig_ast, depth=escalate_bound
                    )
                    if ant_st == "REACHABLE":
                        base_reachable_ae.append(ps_ae.entry)
            return base_reachable_ae

        for lout in l_outcomes:
            llbl = domain_tv.printable(lout.case.label)
            vprops = list(lout.violated_properties)
            raw_st_out = lout.raw_status
            if lout.raw_status == "VIOLATION":
                l_st = "LIVENESS_REQUIRED"
                print(f"[meta]   PASS (liveness-supporting -> VIOLATION): '{llbl}'")
            elif lout.raw_status == "VACUOUS":
                l_st = "VACUOUS"
                tag = "FAIL" if strict else "WARN"
                print(f"[meta]   {tag} (liveness-support -> VACUOUS; fair run eliminated, not counted as supporting): '{llbl}'")
                liveness_failures += 1
            elif lout.raw_status == "VERIFIED":
                broken_aes: list[str] = []
                if ae_prop_sources:
                    reach_aes = _get_base_reachable_ae()
                    if reach_aes:
                        m_decl = declarative_domain.parse_declarative_spec(
                            schema, lout.case.mutated_text, source_name=source_name
                        )
                        m_xry = bc.parse_spec(declarative_domain.emit_xry(m_decl))
                        for pe in reach_aes:
                            m_trig, _ = m_xry.always_eventuallies[pe.index]
                            m_ant, _ = mutator.check_antecedent_reachability(
                                m_xry, m_trig, depth=escalate_bound
                            )
                            if m_ant == "ANTECEDENT_FAILURE":
                                broken_aes.append(pe.id)
                if broken_aes:
                    l_st = "LIVENESS_TRIGGER_REQUIRED"
                    raw_st_out = "VERIFIED (trigger unreachable)"
                    print(f"[meta]   PASS (liveness-supporting -> trigger unreachable): '{llbl}'")
                    if track_props is not None:
                        vprops = broken_aes
                elif lout.case.allow_redundant:
                    l_st = "REDUNDANT_ALLOWED"
                    print(f"[meta]   REDUNDANT (allowed): '{llbl}'")
                else:
                    l_st = "LIVENESS_REDUNDANT"
                    tag = "FAIL" if strict else "WARN"
                    print(f"[meta]   {tag} (liveness-redundant -> VERIFIED): '{llbl}'")
                    liveness_failures += 1
            else:
                l_st = "INCONCLUSIVE"
                tag = "FAIL" if strict else "WARN"
                print(f"[meta]   {tag} (liveness-support -> {lout.raw_status}): '{llbl}'")
                liveness_failures += 1
            liveness_rows.append({
                "label": llbl,
                "kind": lout.case.kind,
                "status": l_st,
                "raw_status": raw_st_out,
                "violated_properties": vprops,
            })
        if not liveness_rows:
            print("[meta]   (no mutable transitions/actions found)")

    if traceability:
        for ln in mutator.format_traceability_lines(prop_entries, weakening_rows + liveness_rows, strengthening_rows):
            print(ln)

    if json_out is not None:
        prot_by_prop: dict[str, list[str]] = {p.id: [] for p in prop_entries}
        for row in weakening_rows + liveness_rows:
            for pid in row.get("violated_properties") or []:
                prot_by_prop.setdefault(pid, []).append(str(row["label"]))
        st_by_prop: dict[str, list[mutator.PropertyCheckOutcome]] = {p.id: [] for p in prop_entries}
        for sr in strengthening_rows:
            st_by_prop.setdefault(sr.prop_id, []).append(sr)
        prop_json_rows: list[dict[str, Any]] = []
        for p in prop_entries:
            nt_val, nt_status = mutator.summarize_property_non_triviality(st_by_prop.get(p.id, []))
            prop_json_rows.append({
                "id": p.id,
                "kind": p.kind,
                "label": domain_tv.printable(p.label),
                "allow_stronger": p.allow_stronger,
                "protecting_constraints": prot_by_prop.get(p.id, []),
                "non_trivial": nt_val,
                "non_trivial_status": nt_status,
            })
        mutator.write_json_report(
            json_out,
            {
                "domain": schema.name,
                "base_status": base_res.status,
                "mode": decl_spec.mode,
                "traceability_scope": "single_counterexample_witness",
                "properties": prop_json_rows,
                "weakening_mutants": weakening_rows,
                "property_strengthening": [
                    {
                        "prop_id": c.prop_id,
                        "label": c.label,
                        "kind": c.kind,
                        "status": c.status,
                        "raw_status": c.raw_status,
                        "allow_stronger": c.allow_stronger,
                    }
                    for c in strengthening_rows
                ],
                "liveness_support": liveness_rows,
            },
        )

    if not mutants and not strengthening_rows and not liveness_rows:
        print(
            "[meta] FAIL: no checks executed (no weakening mutants, strengthenable properties, "
            "or liveness-support transitions); nothing was shown to matter."
        )
        return 1

    if survived > 0:
        return 1
    if strict and (
        reach_warnings > 0
        or reachability_over_budget
        or vacuous > 0
        or inconclusive > 0
        or prop_failures > 0
        or liveness_failures > 0
    ):
        return 1
    return 0


_REAL_VERIFY_ONE_DECL = declarative_domain._verify_one_declarative
_REAL_PARSE_DECL_SPEC = declarative_domain.parse_declarative_spec
_REAL_EMIT_XRY = declarative_domain.emit_xry
_REAL_BUILD_SEMANTICS = declarative_domain.build_semantics
_REAL_CROSS_CHECK_EXPLICIT = declarative_domain._cross_check_explicit
_REAL_EXPLORE_REACHABILITY = declarative_domain.explore_reachability
_REAL_VALIDATE_TRANSLATION = domain_tv.validate_translation
_REAL_CHECK_REACHABILITY = check_reachability
_REAL_GENERATE_MUTANTS = generate_mutants
_REAL_GEN_PROP_MUTANTS = generate_property_strengthening_mutants
_REAL_GEN_LIVENESS_MUTANTS = generate_liveness_support_mutants
_REAL_VERIFY_SINGLE_MUTANT = _verify_single_mutant
_REAL_EVAL_MUTANTS_PARALLEL = _eval_mutants_parallel
_REAL_EXTRACT_DECL_PROPS = _extract_declarative_properties
_REAL_IDENTIFY_VIOLATED = mutator.identify_violated_properties
_REAL_STRENGTHEN_INT = mutator.strengthen_int_comparisons
_REAL_FORMAT_TRACE = mutator.format_traceability_lines
_REAL_WRITE_JSON = mutator.write_json_report
