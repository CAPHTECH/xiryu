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

import bmc_compiler as bc
import declarative_domain
import domain_engine
import domain_tv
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


# ------------------------------------------------------------------ Helpers
def _strip_outer_parens(expr: str) -> str:
    s = expr.strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        wraps_all = True
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    wraps_all = False
                    break
        if wraps_all and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _split_top_level_and(expr: str) -> list[str]:
    """Split a boolean expression into top-level `and` conjuncts.

    Returns `[expr]` (unsplit) if top-level `or`, `->`, or `<->` appears at
    parenthesis depth 0 so we only drop genuine conjunction components.
    """
    s = _strip_outer_parens(expr)
    if not s:
        return [s]

    pdepth = 0
    bdepth = 0
    split_spans: list[tuple[int, int]] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "(":
            pdepth += 1
            i += 1
        elif ch == ")":
            if pdepth > 0:
                pdepth -= 1
            i += 1
        elif ch == "[":
            bdepth += 1
            i += 1
        elif ch == "]":
            if bdepth > 0:
                bdepth -= 1
            i += 1
        elif pdepth == 0 and bdepth == 0:
            if s.startswith("<->", i) or s.startswith("->", i):
                return [s]
            if ch.isalpha() or ch == "_":
                j = i
                while j < n and (s[j].isalnum() or s[j] == "_"):
                    j += 1
                word = s[i:j]
                if word == "or":
                    return [s]
                if word == "and":
                    split_spans.append((i, j))
                i = j
            else:
                i += 1
        else:
            i += 1

    if not split_spans:
        return [s]

    parts: list[str] = []
    prev = 0
    for start, end in split_spans:
        chunk = s[prev:start].strip()
        if not chunk:
            return [s]
        parts.append(chunk)
        prev = end
    tail = s[prev:].strip()
    if not tail:
        return [s]
    parts.append(tail)
    return parts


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


def _resolve_declarative_schema(domain: str) -> declarative_domain.DeclarativeSchema:
    schema_path = declarative_domain.is_declarative_domain(domain)
    if schema_path is None:
        if (declarative_domain.DOMAINS_DIR / domain).is_dir() or Path(domain).is_dir():
            raise XiryuError(
                f"`meta --domain` currently supports declarative .toml DSFLs only "
                f"(got Python domain {domain!r})"
            )
        raise XiryuError(
            f"unknown domain {domain!r}; `meta --domain` currently supports declarative .toml DSFLs"
        )
    return declarative_domain.load_declarative_schema(schema_path)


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


# ------------------------------------------------------------------ Mutant Evaluation
def _verify_single_mutant(
    schema: declarative_domain.DeclarativeSchema,
    case: MutantCase,
    *,
    source_name: str,
    escalate_bound: int | None,
    verify_tv: bool,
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

    if raw_status == "VIOLATION":
        status = "ASSUME_REQUIRED" if case.kind in _ASSUME_REMOVAL_KINDS else "CAUGHT"
    elif raw_status == "VERIFIED":
        status = "REDUNDANT_ALLOWED" if case.allow_redundant else "SURVIVED"
    elif raw_status == "VACUOUS":
        status = "VACUOUS"
    else:
        status = "INCONCLUSIVE"

    return MutantOutcome(case=case, status=status, raw_status=raw_status, detail=hint)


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

    schema = _resolve_declarative_schema(domain)
    text = runner._read_input(spec_path)
    base_dir, source_name = runner.include_base(spec_path)
    if source_name is None:
        source_name = str(spec_path)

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
        reach = check_reachability(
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

    # 3. Generate Domain-Level Pre-Expansion Mutants
    mutants = generate_mutants(
        schema,
        decl_spec,
        resolved_lines,
        root_source_name=source_name,
    )
    if not mutants:
        print(
            "[meta] FAIL: no mutants generated (no when / guard / apply / assume / rule / deny / fair clauses); "
            "nothing was shown to matter."
        )
        return 1

    # 4. Parallel Execution of Mutants
    escalate_bound = auto_steps if auto_steps is not None else depth
    worker_count = jobs if jobs is not None else min(len(mutants), max(1, min(4, os.cpu_count() or 1)))
    worker_count = max(1, min(worker_count, len(mutants)))

    # Raise recursion limit once around the pool so worker threads never race on setrecursionlimit.
    old_limit = sys.getrecursionlimit()
    if old_limit < 2000:
        sys.setrecursionlimit(2000)
    try:
        outcomes: list[MutantOutcome]
        if worker_count == 1:
            outcomes = [
                _verify_single_mutant(
                    schema,
                    m,
                    source_name=source_name,
                    escalate_bound=escalate_bound,
                    verify_tv=verify_mutants_tv,
                )
                for m in mutants
            ]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
                futs = [
                    pool.submit(
                        _verify_single_mutant,
                        schema,
                        m,
                        source_name=source_name,
                        escalate_bound=escalate_bound,
                        verify_tv=verify_mutants_tv,
                    )
                    for m in mutants
                ]
                outcomes = [f.result() for f in futs]
    finally:
        if old_limit < 2000:
            sys.setrecursionlimit(old_limit)

    caught = 0
    assume_required = 0
    survived = 0
    redundant_allowed = 0
    vacuous = 0
    inconclusive = 0

    for out in outcomes:
        lbl = domain_tv.printable(out.case.label)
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

    if survived > 0:
        return 1
    if strict and (reach_warnings > 0 or reachability_over_budget or vacuous > 0 or inconclusive > 0):
        return 1
    return 0
