"""Untrusted compiler lowering `.aflow` (approval_flow DSL) specs into `.xry` IR."""
from __future__ import annotations

import re
from dataclasses import dataclass

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_RE = re.compile(r"^(0|[1-9][0-9]*)$")
_COUNTER_CMP_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(<=|>=|==|!=|<|>)\s*(-?[0-9]+)$")
_TRANS_HDR_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*->\s*([A-Za-z_][A-Za-z0-9_]*)\s+by\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+(.*))?$"
)

_CLAUSE_KEYWORDS = ("when", "set", "clear", "inc", "reset")


@dataclass(frozen=True)
class GuardAtom:
    kind: str  # "flag" | "cmp"
    name: str
    negated: bool = False
    op: str = ""
    rhs: int = 0


@dataclass(frozen=True)
class Transition:
    name: str
    src: str
    dst: str
    role: str
    guard: tuple[GuardAtom, ...]
    sets: tuple[str, ...]
    clears: tuple[str, ...]
    incs: tuple[str, ...]
    resets: tuple[str, ...]


@dataclass(frozen=True)
class FlowSpec:
    horizon: int
    states: tuple[str, ...]
    initial: str
    roles: tuple[str, ...]
    flags: tuple[str, ...]
    counters: dict[str, int]
    assumes: tuple[tuple[GuardAtom, ...], ...]
    denies: tuple[tuple[str, str], ...]
    transitions: tuple[Transition, ...]
    forbid_states: tuple[tuple[str, tuple[GuardAtom, ...]], ...]
    forbid_flags: tuple[tuple[str, tuple[GuardAtom, ...]], ...]
    require_befores: tuple[tuple[str, str, str], ...]


def _err(line_no: int, msg: str) -> ValueError:
    return ValueError(f"approval_flow line {line_no}: {msg}")


def _check_ident(tok: str, line_no: int, what: str) -> str:
    if not _IDENT_RE.fullmatch(tok):
        raise _err(line_no, f"invalid {what} identifier {tok!r}")
    return tok


def _split_csv(body: str, line_no: int, what: str) -> list[str]:
    parts = [p.strip() for p in body.split(",")]
    if not parts or any(not p for p in parts):
        raise _err(line_no, f"empty entry in {what} list")
    out: list[str] = []
    for p in parts:
        _check_ident(p, line_no, what)
        if p in out:
            raise _err(line_no, f"duplicate {what} {p!r}")
        out.append(p)
    return out


def _parse_guard(
    expr: str, flags: set[str], counters: dict[str, int], line_no: int
) -> tuple[GuardAtom, ...]:
    raw_atoms = [p.strip() for p in re.split(r"\s+and\s+", expr.strip())]
    if not raw_atoms or any(not a for a in raw_atoms):
        raise _err(line_no, f"invalid guard expression {expr!r}")
    atoms: list[GuardAtom] = []
    for atom in raw_atoms:
        if atom.startswith("!"):
            fname = atom[1:].strip()
            if fname not in flags:
                raise _err(line_no, f"undeclared flag {fname!r} in guard")
            atoms.append(GuardAtom(kind="flag", name=fname, negated=True))
            continue
        m_cmp = _COUNTER_CMP_RE.fullmatch(atom)
        if m_cmp:
            cname, op, val_s = m_cmp.group(1), m_cmp.group(2), m_cmp.group(3)
            if cname not in counters:
                raise _err(line_no, f"undeclared counter {cname!r} in guard")
            val = int(val_s)
            hi = counters[cname]
            if val < 0 or val > hi:
                raise _err(line_no, f"value {val} out of counter range 0..{hi} for {cname!r}")
            atoms.append(GuardAtom(kind="cmp", name=cname, op=op, rhs=val))
            continue
        if atom in flags:
            atoms.append(GuardAtom(kind="flag", name=atom, negated=False))
            continue
        raise _err(line_no, f"invalid guard atom {atom!r}")
    return tuple(atoms)


def _split_transition_clauses(tail: str, line_no: int) -> dict[str, str]:
    if not tail or not tail.strip():
        return {}
    tokens = tail.strip().split()
    sections: dict[str, list[str]] = {}
    cur_kw: str | None = None
    for tok in tokens:
        if tok in _CLAUSE_KEYWORDS:
            if tok in sections:
                raise _err(line_no, f"duplicate transition clause {tok!r}")
            cur_kw = tok
            sections[cur_kw] = []
        else:
            if cur_kw is None:
                raise _err(line_no, f"unexpected token {tok!r} before transition clause keyword")
            sections[cur_kw].append(tok)
    out: dict[str, str] = {}
    for kw, toks in sections.items():
        if not toks:
            raise _err(line_no, f"transition clause {kw!r} has empty argument")
        out[kw] = " ".join(toks)
    return out


def parse_flow_spec(text: str) -> FlowSpec:
    if "\r" in text:
        raise ValueError("approval_flow: CR characters are not supported")

    horizon = 5
    horizon_seen = False
    states: list[str] | None = None
    initial: str | None = None
    roles: list[str] | None = None
    flags: list[str] = []
    flags_seen = False
    counters: dict[str, int] = {}
    raw_assumes: list[tuple[int, str]] = []
    raw_denies: list[tuple[int, str, str]] = []
    raw_transitions: list[tuple[int, str]] = []
    raw_forbid_states: list[tuple[int, str]] = []
    raw_forbid_flags: list[tuple[int, str]] = []
    raw_requires: list[tuple[int, str]] = []

    for line_no, raw in enumerate(text.split("\n"), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("horizon "):
            if horizon_seen:
                raise _err(line_no, "duplicate `horizon`")
            val_s = line[8:].strip()
            if not _INT_RE.fullmatch(val_s):
                raise _err(line_no, f"horizon must be an integer 0..12, got {val_s!r}")
            horizon = int(val_s)
            if horizon < 0 or horizon > 12:
                raise _err(line_no, f"horizon must be in 0..12, got {horizon}")
            horizon_seen = True
        elif line.startswith("states "):
            if states is not None:
                raise _err(line_no, "duplicate `states`")
            states = _split_csv(line[7:], line_no, "state")
            if len(states) < 2 or len(states) > 16:
                raise _err(line_no, "states count must be in 2..16")
        elif line.startswith("initial "):
            if initial is not None:
                raise _err(line_no, "duplicate `initial`")
            initial = _check_ident(line[8:].strip(), line_no, "initial state")
        elif line.startswith("roles "):
            if roles is not None:
                raise _err(line_no, "duplicate `roles`")
            roles = _split_csv(line[6:], line_no, "role")
            if len(roles) < 1 or len(roles) > 8:
                raise _err(line_no, "roles count must be in 1..8")
        elif line.startswith("flags "):
            if flags_seen:
                raise _err(line_no, "duplicate `flags`")
            flags = _split_csv(line[6:], line_no, "flag")
            if len(flags) > 16:
                raise _err(line_no, "flags count must be <= 16")
            flags_seen = True
        elif line.startswith("counter "):
            parts = line[8:].strip().split()
            if len(parts) != 2 or not _INT_RE.fullmatch(parts[1]):
                raise _err(line_no, "`counter` needs the form `counter <name> <max>`")
            cname = _check_ident(parts[0], line_no, "counter")
            cmax = int(parts[1])
            if cmax < 1 or cmax > 10:
                raise _err(line_no, f"counter max must be in 1..10, got {cmax}")
            if cname in counters:
                raise _err(line_no, f"duplicate counter {cname!r}")
            counters[cname] = cmax
        elif line.startswith("assume "):
            body = line[7:].strip()
            if not body:
                raise _err(line_no, "`assume` needs a guard expression")
            raw_assumes.append((line_no, body))
        elif line.startswith("deny "):
            parts = line[5:].strip().split()
            if len(parts) != 2:
                raise _err(line_no, "`deny` needs the form `deny <role> <transition>`")
            raw_denies.append(
                (
                    line_no,
                    _check_ident(parts[0], line_no, "role"),
                    _check_ident(parts[1], line_no, "transition"),
                )
            )
        elif line.startswith("transition "):
            raw_transitions.append((line_no, line[11:].strip()))
        elif line.startswith("forbid_state "):
            raw_forbid_states.append((line_no, line[13:].strip()))
        elif line.startswith("forbid_flag "):
            raw_forbid_flags.append((line_no, line[12:].strip()))
        elif line.startswith("require_before "):
            raw_requires.append((line_no, line[15:].strip()))
        else:
            raise _err(line_no, f"unrecognized directive: {line!r}")

    if states is None:
        raise ValueError("approval_flow: missing `states` declaration")
    if initial is None:
        raise ValueError("approval_flow: missing `initial` declaration")
    if initial not in states:
        raise ValueError(f"approval_flow: initial state {initial!r} is not declared")
    if roles is None:
        raise ValueError("approval_flow: missing `roles` declaration")

    state_set = set(states)
    role_set = set(roles)
    flag_set = set(flags)
    if flag_set & set(counters):
        overlap = sorted(flag_set & set(counters))[0]
        raise ValueError(f"approval_flow: identifier {overlap!r} declared as both flag and counter")

    assumes = tuple(
        _parse_guard(expr, flag_set, counters, ln) for ln, expr in raw_assumes
    )

    transitions: list[Transition] = []
    seen_tr_names: set[str] = set()
    for ln, body in raw_transitions:
        m = _TRANS_HDR_RE.fullmatch(body)
        if not m:
            raise _err(
                ln,
                "`transition` needs `transition <name>: <src> -> <dst> by <role> [clauses]`",
            )
        tname, src, dst, role, tail = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5) or ""
        if tname in seen_tr_names:
            raise _err(ln, f"duplicate transition {tname!r}")
        if src not in state_set:
            raise _err(ln, f"undeclared source state {src!r}")
        if dst not in state_set:
            raise _err(ln, f"undeclared target state {dst!r}")
        if role not in role_set:
            raise _err(ln, f"undeclared role {role!r}")
        seen_tr_names.add(tname)

        clauses = _split_transition_clauses(tail, ln)
        guard = (
            _parse_guard(clauses["when"], flag_set, counters, ln) if "when" in clauses else ()
        )
        sets = _split_csv(clauses["set"], ln, "flag") if "set" in clauses else []
        clears = _split_csv(clauses["clear"], ln, "flag") if "clear" in clauses else []
        incs = _split_csv(clauses["inc"], ln, "counter") if "inc" in clauses else []
        resets = _split_csv(clauses["reset"], ln, "counter") if "reset" in clauses else []

        for f in sets:
            if f not in flag_set:
                raise _err(ln, f"undeclared flag {f!r} in `set`")
        for f in clears:
            if f not in flag_set:
                raise _err(ln, f"undeclared flag {f!r} in `clear`")
        if set(sets) & set(clears):
            both = sorted(set(sets) & set(clears))[0]
            raise _err(ln, f"flag {both!r} cannot be both `set` and `clear` in one transition")

        for c in incs:
            if c not in counters:
                raise _err(ln, f"undeclared counter {c!r} in `inc`")
        for c in resets:
            if c not in counters:
                raise _err(ln, f"undeclared counter {c!r} in `reset`")
        if set(incs) & set(resets):
            both = sorted(set(incs) & set(resets))[0]
            raise _err(ln, f"counter {both!r} cannot be both `inc` and `reset` in one transition")

        transitions.append(
            Transition(
                name=tname,
                src=src,
                dst=dst,
                role=role,
                guard=guard,
                sets=tuple(sets),
                clears=tuple(clears),
                incs=tuple(incs),
                resets=tuple(resets),
            )
        )

    denies: list[tuple[str, str]] = []
    for ln, role, tname in raw_denies:
        if role not in role_set:
            raise _err(ln, f"undeclared role {role!r} in `deny`")
        if tname not in seen_tr_names:
            raise _err(ln, f"undeclared transition {tname!r} in `deny`")
        denies.append((role, tname))

    forbid_states: list[tuple[str, tuple[GuardAtom, ...]]] = []
    for ln, body in raw_forbid_states:
        if " when " in body:
            st_s, g_s = body.split(" when ", 1)
            g = _parse_guard(g_s, flag_set, counters, ln)
        else:
            st_s, g = body, ()
        st = st_s.strip()
        if st not in state_set:
            raise _err(ln, f"undeclared state {st!r} in `forbid_state`")
        forbid_states.append((st, g))

    forbid_flags: list[tuple[str, tuple[GuardAtom, ...]]] = []
    for ln, body in raw_forbid_flags:
        if " when " in body:
            fl_s, g_s = body.split(" when ", 1)
            g = _parse_guard(g_s, flag_set, counters, ln)
        else:
            fl_s, g = body, ()
        fl = fl_s.strip()
        if fl not in flag_set:
            raise _err(ln, f"undeclared flag {fl!r} in `forbid_flag`")
        forbid_flags.append((fl, g))

    require_befores: list[tuple[str, str, str]] = []
    for ln, body in raw_requires:
        parts = body.split()
        if len(parts) != 2 or ":" not in parts[0]:
            raise _err(ln, "`require_before` needs `state:<S> <flag>` or `flag:<f1> <f2>`")
        kind, target = parts[0].split(":", 1)
        req_flag = parts[1].strip()
        if req_flag not in flag_set:
            raise _err(ln, f"undeclared required flag {req_flag!r} in `require_before`")
        if kind == "state":
            if target not in state_set:
                raise _err(ln, f"undeclared state {target!r} in `require_before`")
            require_befores.append(("state", target, req_flag))
        elif kind == "flag":
            if target not in flag_set:
                raise _err(ln, f"undeclared flag {target!r} in `require_before`")
            require_befores.append(("flag", target, req_flag))
        else:
            raise _err(ln, f"unknown `require_before` target kind {kind!r}")

    if not forbid_states and not forbid_flags and not require_befores:
        raise ValueError("approval_flow: needs at least one property (`forbid_state`, `forbid_flag`, or `require_before`)")

    return FlowSpec(
        horizon=horizon,
        states=tuple(states),
        initial=initial,
        roles=tuple(roles),
        flags=tuple(flags),
        counters=counters,
        assumes=assumes,
        denies=tuple(denies),
        transitions=tuple(transitions),
        forbid_states=tuple(forbid_states),
        forbid_flags=tuple(forbid_flags),
        require_befores=tuple(require_befores),
    )


def _xry_atom(atom: GuardAtom) -> str:
    if atom.kind == "flag":
        return f"not flg_{atom.name}" if atom.negated else f"flg_{atom.name}"
    op_str = atom.op
    return f"cnt_{atom.name} {op_str} {atom.rhs}"


def _xry_guard(atoms: tuple[GuardAtom, ...]) -> str:
    if not atoms:
        return "true"
    return " and ".join(_xry_atom(a) for a in atoms)


def translate(text: str) -> str:
    """Translate an `.aflow` domain spec into `.xry` IR."""
    spec = parse_flow_spec(text)
    lines: list[str] = [
        "mode bmc",
        f"steps {spec.horizon}",
        "enum wf_state = " + " | ".join(f"st_{s}" for s in spec.states),
    ]
    for f in spec.flags:
        lines.append(f"var flg_{f}")
    for cname, cmax in spec.counters.items():
        lines.append(f"int cnt_{cname} 0..{cmax}")

    lines.append(f"init wf_state==st_{spec.initial}")
    for f in spec.flags:
        lines.append(f"init not flg_{f}")
    for cname in spec.counters:
        lines.append(f"init cnt_{cname}==0")

    for ag in spec.assumes:
        lines.append(f"rule {_xry_guard(ag)}")

    denied_pairs = set(spec.denies)
    if not spec.transitions:
        lines.append("trans false")
    else:
        for tr in spec.transitions:
            if (tr.role, tr.name) in denied_pairs:
                lines.append(f"action act_{tr.name}: false => true")
                continue
            guard_parts = [f"wf_state==st_{tr.src}"]
            if tr.guard:
                guard_parts.extend(_xry_atom(a) for a in tr.guard)
            for c in tr.incs:
                cmax = spec.counters[c]
                guard_parts.append(f"cnt_{c} < {cmax}")
            guard_expr = " and ".join(guard_parts)

            eff_parts = [f"next.wf_state==st_{tr.dst}"]
            for f in tr.sets:
                eff_parts.append(f"next.flg_{f}")
            for f in tr.clears:
                eff_parts.append(f"not next.flg_{f}")
            for c in tr.incs:
                eff_parts.append(f"next.cnt_{c} == cnt_{c} + 1")
            for c in tr.resets:
                eff_parts.append(f"next.cnt_{c} == 0")
            eff_expr = " and ".join(eff_parts)
            lines.append(f"action act_{tr.name}: {guard_expr} => {eff_expr}")

    for st, g in spec.forbid_states:
        if g:
            lines.append(f"forbid wf_state==st_{st} and ({_xry_guard(g)})")
        else:
            lines.append(f"forbid wf_state==st_{st}")

    for fl, g in spec.forbid_flags:
        if g:
            lines.append(f"forbid flg_{fl} and ({_xry_guard(g)})")
        else:
            lines.append(f"forbid flg_{fl}")

    for kind, target, req_flag in spec.require_befores:
        lhs = f"wf_state==st_{target}" if kind == "state" else f"flg_{target}"
        lines.append(f"forbid {lhs} and not flg_{req_flag}")

    return "\n".join(lines) + "\n"
