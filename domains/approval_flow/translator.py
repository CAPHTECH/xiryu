"""Untrusted compiler lowering `.aflow` (approval_flow DSL) specs into `.xry` IR."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_RE = re.compile(r"^(0|[1-9][0-9]*)$")
_COUNTER_CMP_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(<=|>=|==|!=|<|>)\s*(-?[0-9]+)$")
_SLOT_CMP_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(==|!=)\s*([A-Za-z_][A-Za-z0-9_]*)$")
_TRANS_HDR_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*->\s*([A-Za-z_][A-Za-z0-9_]*)\s+by\s+"
    r"([A-Za-z_][A-Za-z0-9_]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*)(?:\s+(.*))?$"
)

_CLAUSE_KEYWORDS_CLASSIC = ("when", "set", "clear", "inc", "reset")
_CLAUSE_KEYWORDS = ("when", "set", "clear", "inc", "reset", "record", "clear_record")
_DIRECTIVE_KEYWORDS = (
    "horizon",
    "states",
    "initial",
    "roles",
    "user",
    "records",
    "flags",
    "counter",
    "assume",
    "deny",
    "transition",
    "forbid_state",
    "forbid_flag",
    "require_before",
    "separate",
)

MAX_USERS = 6
MAX_RECORDS = 4
MAX_TRANSITIONS = 32
MAX_EXPANDED_ACTIONS = 64


@dataclass(frozen=True)
class GuardAtom:
    kind: str  # "flag" | "cmp" | "actor_cmp" | "slot_cmp" | "has_role"
    name: str
    negated: bool = False
    op: str = ""
    rhs: int = 0
    target: str = ""  # slot_cmp rhs ("none"|user|slot) or has_role role name
    rhs_kind: str = ""  # "none" | "user" | "slot"
    choices: tuple[str, ...] = ()  # resolved matching users (has_role) or slot domain (slot_cmp)


@dataclass(frozen=True)
class Transition:
    name: str
    src: str
    dst: str
    role: str  # primary / comma-joined display role
    guard: tuple[GuardAtom, ...]
    sets: tuple[str, ...]
    clears: tuple[str, ...]
    incs: tuple[str, ...]
    resets: tuple[str, ...]
    roles: tuple[str, ...] = ()
    records: tuple[str, ...] = ()
    clear_records: tuple[str, ...] = ()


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
    users: tuple[str, ...] = ()
    user_roles: dict[str, tuple[str, ...]] = None  # type: ignore[assignment]
    records: tuple[str, ...] = ()
    separates: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        if self.user_roles is None:
            object.__setattr__(self, "user_roles", {})


def _err(line_no: int, msg: str) -> ValueError:
    return ValueError(f"approval_flow line {line_no}: {msg}")


def _suggest(word: str, candidates: list[str] | tuple[str, ...] | set[str]) -> str:
    pool = sorted(set(candidates))
    if not pool:
        return ""
    matches = difflib.get_close_matches(word, pool, n=1, cutoff=0.6)
    return f" (did you mean {matches[0]!r}?)" if matches else ""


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
    expr: str,
    flags: set[str],
    counters: dict[str, int],
    line_no: int,
    *,
    users: tuple[str, ...] = (),
    user_roles: dict[str, tuple[str, ...]] | None = None,
    roles: set[str] | None = None,
    records: set[str] | None = None,
    allow_actor: bool = False,
) -> tuple[GuardAtom, ...]:
    u_set = set(users)
    u_roles = user_roles or {}
    r_set = roles or set()
    rec_set = records or set()
    raw_atoms = [p.strip() for p in re.split(r"\s+and\s+", expr.strip())]
    if not raw_atoms or any(not a for a in raw_atoms):
        raise _err(line_no, f"invalid guard expression {expr!r}")
    atoms: list[GuardAtom] = []
    var_candidates = sorted(flags | set(counters) | rec_set)
    for atom in raw_atoms:
        if atom.startswith("!"):
            body = atom[1:].strip()
            hr_parts = body.split()
            if len(hr_parts) == 3 and hr_parts[1] == "has_role":
                sname, role = hr_parts[0], hr_parts[2]
                if not u_set:
                    raise _err(line_no, "`has_role` requires at least one `user` declaration")
                if sname not in rec_set:
                    raise _err(line_no, f"undeclared record slot {sname!r} in guard" + _suggest(sname, rec_set))
                if role not in r_set:
                    raise _err(line_no, f"undeclared role {role!r} in `has_role`" + _suggest(role, r_set))
                matching = tuple(u for u in users if role in u_roles[u])
                atoms.append(GuardAtom(kind="has_role", name=sname, negated=True, target=role, choices=matching))
                continue
            fname = body
            if fname not in flags:
                raise _err(line_no, f"undeclared flag {fname!r} in guard" + _suggest(fname, flags))
            atoms.append(GuardAtom(kind="flag", name=fname, negated=True))
            continue

        hr_parts = atom.split()
        if len(hr_parts) == 3 and hr_parts[1] == "has_role":
            sname, role = hr_parts[0], hr_parts[2]
            if not u_set:
                raise _err(line_no, "`has_role` requires at least one `user` declaration")
            if sname not in rec_set:
                raise _err(line_no, f"undeclared record slot {sname!r} in guard" + _suggest(sname, rec_set))
            if role not in r_set:
                raise _err(line_no, f"undeclared role {role!r} in `has_role`" + _suggest(role, r_set))
            matching = tuple(u for u in users if role in u_roles[u])
            atoms.append(GuardAtom(kind="has_role", name=sname, negated=False, target=role, choices=matching))
            continue

        m_cmp = _COUNTER_CMP_RE.fullmatch(atom)
        if m_cmp:
            cname, op, val_s = m_cmp.group(1), m_cmp.group(2), m_cmp.group(3)
            if cname not in counters:
                raise _err(line_no, f"undeclared counter {cname!r} in guard" + _suggest(cname, set(counters)))
            val = int(val_s)
            hi = counters[cname]
            if val < 0 or val > hi:
                raise _err(line_no, f"value {val} out of counter range 0..{hi} for {cname!r}")
            atoms.append(GuardAtom(kind="cmp", name=cname, op=op, rhs=val))
            continue

        m_sc = _SLOT_CMP_RE.fullmatch(atom)
        if m_sc:
            lhs, op, rhs = m_sc.group(1), m_sc.group(2), m_sc.group(3)
            if lhs == "actor":
                if not u_set:
                    raise _err(line_no, "`actor` requires at least one `user` declaration")
                if not allow_actor:
                    raise _err(line_no, "`actor` comparison is allowed only in transition `when` guards")
                if rhs not in rec_set:
                    raise _err(line_no, f"undeclared record slot {rhs!r} in `actor` comparison" + _suggest(rhs, rec_set))
                atoms.append(GuardAtom(kind="actor_cmp", name=rhs, op=op))
                continue
            if lhs in rec_set:
                if not u_set:
                    raise _err(line_no, "record comparison requires at least one `user` declaration")
                if rhs == "none":
                    atoms.append(GuardAtom(kind="slot_cmp", name=lhs, op=op, target="none", rhs_kind="none"))
                elif rhs in u_set:
                    atoms.append(GuardAtom(kind="slot_cmp", name=lhs, op=op, target=rhs, rhs_kind="user"))
                elif rhs in rec_set:
                    atoms.append(
                        GuardAtom(
                            kind="slot_cmp",
                            name=lhs,
                            op=op,
                            target=rhs,
                            rhs_kind="slot",
                            choices=("none",) + users,
                        )
                    )
                else:
                    raise _err(
                        line_no,
                        f"unknown user/record target {rhs!r} in record comparison"
                        + _suggest(rhs, u_set | rec_set | {"none"}),
                    )
                continue
            raise _err(line_no, f"undeclared record slot {lhs!r} in guard" + _suggest(lhs, rec_set | set(counters)))

        if atom in flags:
            atoms.append(GuardAtom(kind="flag", name=atom, negated=False))
            continue
        raise _err(line_no, f"invalid guard atom {atom!r}" + _suggest(atom, var_candidates))
    return tuple(atoms)


def _split_transition_clauses(tail: str, line_no: int, *, allow_user_clauses: bool = False) -> dict[str, str]:
    if not tail or not tail.strip():
        return {}
    clause_kws = _CLAUSE_KEYWORDS if allow_user_clauses else _CLAUSE_KEYWORDS_CLASSIC
    tokens = tail.strip().split()
    sections: dict[str, list[str]] = {}
    cur_kw: str | None = None
    for tok in tokens:
        if tok in clause_kws:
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
    horizon = 5
    horizon_seen = False
    states: list[str] | None = None
    initial: str | None = None
    roles: list[str] | None = None
    users: list[str] = []
    user_roles: dict[str, tuple[str, ...]] = {}
    raw_users: list[tuple[int, str, list[str]]] = []
    records: list[str] = []
    records_line = 0
    records_seen = False
    flags: list[str] = []
    flags_line = 0
    flags_seen = False
    counters: dict[str, int] = {}
    counter_lines: dict[str, int] = {}
    raw_assumes: list[tuple[int, str]] = []
    raw_denies: list[tuple[int, str, str]] = []
    raw_transitions: list[tuple[int, str]] = []
    raw_forbid_states: list[tuple[int, str]] = []
    raw_forbid_flags: list[tuple[int, str]] = []
    raw_requires: list[tuple[int, str]] = []
    raw_separates: list[tuple[int, str]] = []

    raw_lines = text.split("\n")
    for line_no, raw in enumerate(raw_lines, start=1):
        if raw.endswith("\r") and line_no < len(raw_lines):
            raw = raw[:-1]
        if "\r" in raw:
            raise _err(line_no, "bare CR characters are not supported")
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
        elif line.startswith("user "):
            body = line[5:].strip()
            if ":" not in body:
                raise _err(line_no, "`user` needs the form `user <name>: <r1>, <r2>, ...`")
            uname_s, rlist_s = body.split(":", 1)
            uname = _check_ident(uname_s.strip(), line_no, "user")
            if "__" in uname:
                raise _err(line_no, f"user name {uname!r} cannot contain '__'")
            if uname in ("none", "actor", "record", "clear_record"):
                raise _err(line_no, f"{uname!r} is a reserved name and cannot be a user")
            if uname in user_roles:
                raise _err(line_no, f"duplicate user {uname!r}")
            uroles = _split_csv(rlist_s, line_no, "user role")
            if len(uroles) > 8:
                raise _err(line_no, f"user {uname!r} exceeds maximum 8 roles")
            if len(users) >= MAX_USERS:
                raise _err(line_no, f"users count exceeds maximum {MAX_USERS}")
            users.append(uname)
            user_roles[uname] = tuple(uroles)
            raw_users.append((line_no, uname, uroles))
        elif line.startswith("records "):
            if records_seen:
                raise _err(line_no, "duplicate `records`")
            records = _split_csv(line[8:], line_no, "record")
            if len(records) > MAX_RECORDS:
                raise _err(line_no, f"records count exceeds maximum {MAX_RECORDS}")
            for rname in records:
                if rname in ("none", "actor", "record", "clear_record"):
                    raise _err(line_no, f"{rname!r} is a reserved name and cannot be a record slot")
            records_line = line_no
            records_seen = True
        elif line.startswith("flags "):
            if flags_seen:
                raise _err(line_no, "duplicate `flags`")
            flags = _split_csv(line[6:], line_no, "flag")
            if len(flags) > 16:
                raise _err(line_no, "flags count must be <= 16")
            flags_line = line_no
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
            counter_lines[cname] = line_no
        elif line.startswith("assume "):
            body = line[7:].strip()
            if not body:
                raise _err(line_no, "`assume` needs a guard expression")
            raw_assumes.append((line_no, body))
        elif line.startswith("deny "):
            parts = line[5:].strip().split()
            if len(parts) != 2:
                raise _err(line_no, "`deny` needs the form `deny <role|user> <transition>`")
            raw_denies.append(
                (
                    line_no,
                    _check_ident(parts[0], line_no, "role or user"),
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
        elif line.startswith("separate "):
            raw_separates.append((line_no, line[9:].strip()))
        else:
            kw = line.split(None, 1)[0]
            raise _err(line_no, f"unrecognized directive: {line!r}" + _suggest(kw, _DIRECTIVE_KEYWORDS))

    if states is None:
        raise ValueError("approval_flow: missing `states` declaration")
    if roles is None:
        raise ValueError("approval_flow: missing `roles` declaration")
    if initial is None:
        raise ValueError("approval_flow: missing `initial` declaration")
    if initial not in states:
        raise ValueError(f"approval_flow: initial state {initial!r} is not declared" + _suggest(initial, states))

    state_set = set(states)
    role_set = set(roles)
    user_set = set(users)
    rec_set = set(records)
    flag_set = set(flags)
    if flag_set & set(counters):
        overlap = sorted(flag_set & set(counters))[0]
        raise ValueError(f"approval_flow: identifier {overlap!r} declared as both flag and counter")

    if users:
        for fn in flags:
            if fn in ("none", "actor", "record", "clear_record"):
                raise _err(flags_line, f"{fn!r} is a reserved name when `user` is declared and cannot be a flag")
        for cn, cln in counter_lines.items():
            if cn in ("none", "actor", "record", "clear_record"):
                raise _err(cln, f"{cn!r} is a reserved name when `user` is declared and cannot be a counter")
    if records and not users:
        raise _err(records_line, "`records` requires at least one `user` declaration")
    for ln, uname, uroles in raw_users:
        for r in uroles:
            if r not in role_set:
                raise _err(ln, f"undeclared role {r!r} for user {uname!r}" + _suggest(r, role_set))
    for ln, uname, _ur in raw_users:
        if uname in (state_set | role_set | flag_set | set(counters) | rec_set):
            raise _err(ln, f"user {uname!r} collides with another declaration")
    for s in records:
        if s in (user_set | role_set | flag_set | set(counters)):
            raise _err(records_line, f"record slot {s!r} collides with another declaration")

    user_tup = tuple(users)
    assumes = tuple(
        _parse_guard(expr, flag_set, counters, ln, users=user_tup, user_roles=user_roles, roles=role_set, records=rec_set)
        for ln, expr in raw_assumes
    )

    if users and len(raw_transitions) > MAX_TRANSITIONS:
        raise _err(raw_transitions[MAX_TRANSITIONS][0], f"transitions count exceeds maximum {MAX_TRANSITIONS}")

    transitions: list[Transition] = []
    seen_tr_names: set[str] = set()
    expanded_actions_count = 0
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
        if users and "__" in tname:
            raise _err(ln, f"transition name {tname!r} cannot contain '__' when users are declared")
        if src not in state_set:
            raise _err(ln, f"undeclared source state {src!r}" + _suggest(src, state_set))
        if dst not in state_set:
            raise _err(ln, f"undeclared target state {dst!r}" + _suggest(dst, state_set))
        raw_role_toks = [r.strip() for r in role.split(",")]
        if len(raw_role_toks) > 1 and not users:
            raise _err(ln, "multiple roles in `by` require at least one `user` declaration")
        if len(set(raw_role_toks)) != len(raw_role_toks):
            raise _err(ln, f"duplicate role in `transition {tname}` `by` list")
        for r_chk in raw_role_toks:
            if r_chk not in role_set:
                raise _err(ln, f"undeclared role {r_chk!r}" + _suggest(r_chk, role_set))
        seen_tr_names.add(tname)
        tr_roles = tuple(r.strip() for r in role.split(","))

        clauses = _split_transition_clauses(tail, ln, allow_user_clauses=bool(users))
        guard = (
            _parse_guard(
                clauses["when"],
                flag_set,
                counters,
                ln,
                users=user_tup,
                user_roles=user_roles,
                roles=role_set,
                records=rec_set,
                allow_actor=True,
            )
            if "when" in clauses
            else ()
        )
        sets = _split_csv(clauses["set"], ln, "flag") if "set" in clauses else []
        clears = _split_csv(clauses["clear"], ln, "flag") if "clear" in clauses else []
        incs = _split_csv(clauses["inc"], ln, "counter") if "inc" in clauses else []
        resets = _split_csv(clauses["reset"], ln, "counter") if "reset" in clauses else []
        tr_records = _split_csv(clauses["record"], ln, "record") if "record" in clauses else []
        tr_clear_records = _split_csv(clauses["clear_record"], ln, "record") if "clear_record" in clauses else []

        if (tr_records or tr_clear_records) and not users:
            raise _err(ln, "`record` / `clear_record` requires at least one `user` declaration")

        for f in sets:
            if f not in flag_set:
                raise _err(ln, f"undeclared flag {f!r} in `set`" + _suggest(f, flag_set))
        for f in clears:
            if f not in flag_set:
                raise _err(ln, f"undeclared flag {f!r} in `clear`" + _suggest(f, flag_set))
        if set(sets) & set(clears):
            both = sorted(set(sets) & set(clears))[0]
            raise _err(ln, f"flag {both!r} cannot be both `set` and `clear` in one transition")

        for c in incs:
            if c not in counters:
                raise _err(ln, f"undeclared counter {c!r} in `inc`" + _suggest(c, counters))
        for c in resets:
            if c not in counters:
                raise _err(ln, f"undeclared counter {c!r} in `reset`" + _suggest(c, counters))
        if set(incs) & set(resets):
            both = sorted(set(incs) & set(resets))[0]
            raise _err(ln, f"counter {both!r} cannot be both `inc` and `reset` in one transition")

        for s in tr_records:
            if s not in rec_set:
                raise _err(ln, f"undeclared record slot {s!r} in `record`" + _suggest(s, rec_set))
        for s in tr_clear_records:
            if s not in rec_set:
                raise _err(ln, f"undeclared record slot {s!r} in `clear_record`" + _suggest(s, rec_set))
        if set(tr_records) & set(tr_clear_records):
            both = sorted(set(tr_records) & set(tr_clear_records))[0]
            raise _err(ln, f"record slot {both!r} cannot be both `record` and `clear_record` in one transition")

        if users:
            elig = [u for u in users if set(user_roles[u]) & set(tr_roles)]
            expanded_actions_count += len(elig) if elig else 1
            if expanded_actions_count > MAX_EXPANDED_ACTIONS:
                raise _err(ln, f"expanded user-mode actions exceed maximum {MAX_EXPANDED_ACTIONS}")

        transitions.append(
            Transition(
                name=tname,
                src=src,
                dst=dst,
                role=tr_roles[0] if len(tr_roles) == 1 else ", ".join(tr_roles),
                guard=guard,
                sets=tuple(sets),
                clears=tuple(clears),
                incs=tuple(incs),
                resets=tuple(resets),
                roles=tr_roles,
                records=tuple(tr_records),
                clear_records=tuple(tr_clear_records),
            )
        )

    denies: list[tuple[str, str]] = []
    for ln, actor_or_role, tname in raw_denies:
        if actor_or_role not in role_set and actor_or_role not in user_set:
            raise _err(
                ln,
                f"undeclared role{' or user' if users else ''} {actor_or_role!r} in `deny`"
                + _suggest(actor_or_role, role_set | user_set),
            )
        if tname not in seen_tr_names:
            raise _err(ln, f"undeclared transition {tname!r} in `deny`" + _suggest(tname, seen_tr_names))
        denies.append((actor_or_role, tname))

    forbid_states: list[tuple[str, tuple[GuardAtom, ...]]] = []
    for ln, body in raw_forbid_states:
        if " when " in body:
            st_s, g_s = body.split(" when ", 1)
            g = _parse_guard(g_s, flag_set, counters, ln, users=user_tup, user_roles=user_roles, roles=role_set, records=rec_set)
        else:
            st_s, g = body, ()
        st = st_s.strip()
        if st not in state_set:
            raise _err(ln, f"undeclared state {st!r} in `forbid_state`" + _suggest(st, state_set))
        forbid_states.append((st, g))

    forbid_flags: list[tuple[str, tuple[GuardAtom, ...]]] = []
    for ln, body in raw_forbid_flags:
        if " when " in body:
            fl_s, g_s = body.split(" when ", 1)
            g = _parse_guard(g_s, flag_set, counters, ln, users=user_tup, user_roles=user_roles, roles=role_set, records=rec_set)
        else:
            fl_s, g = body, ()
        fl = fl_s.strip()
        if fl not in flag_set:
            raise _err(ln, f"undeclared flag {fl!r} in `forbid_flag`" + _suggest(fl, flag_set))
        forbid_flags.append((fl, g))

    require_befores: list[tuple[str, str, str]] = []
    for ln, body in raw_requires:
        parts = body.split()
        if len(parts) != 2 or ":" not in parts[0]:
            raise _err(ln, "`require_before` needs `state:<S> <flag>` or `flag:<f1> <f2>`")
        kind, target = parts[0].split(":", 1)
        req_flag = parts[1].strip()
        if req_flag not in flag_set:
            raise _err(ln, f"undeclared required flag {req_flag!r} in `require_before`" + _suggest(req_flag, flag_set))
        if kind == "state":
            if target not in state_set:
                raise _err(ln, f"undeclared state {target!r} in `require_before`" + _suggest(target, state_set))
            require_befores.append(("state", target, req_flag))
        elif kind == "flag":
            if target not in flag_set:
                raise _err(ln, f"undeclared flag {target!r} in `require_before`" + _suggest(target, flag_set))
            require_befores.append(("flag", target, req_flag))
        else:
            raise _err(ln, f"unknown `require_before` target kind {kind!r}")

    separates: list[tuple[str, str]] = []
    for ln, body in raw_separates:
        if not users:
            raise _err(ln, "`separate` requires at least one `user` declaration")
        parts = body.split()
        if len(parts) != 2:
            raise _err(ln, "`separate` needs the form `separate <slot1> <slot2>`")
        s1 = _check_ident(parts[0], ln, "record slot")
        s2 = _check_ident(parts[1], ln, "record slot")
        if s1 not in rec_set:
            raise _err(ln, f"undeclared record slot {s1!r} in `separate`" + _suggest(s1, rec_set))
        if s2 not in rec_set:
            raise _err(ln, f"undeclared record slot {s2!r} in `separate`" + _suggest(s2, rec_set))
        if s1 == s2:
            raise _err(ln, f"`separate` slots must be distinct, got {s1!r} twice")
        separates.append((s1, s2))

    if not forbid_states and not forbid_flags and not require_befores and not separates:
        raise ValueError(
            "approval_flow: needs at least one property (`forbid_state`, `forbid_flag`, `require_before`, or `separate`)"
        )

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
        users=tuple(users),
        user_roles=user_roles,
        records=tuple(records),
        separates=tuple(separates),
    )


def _xry_atom(atom: GuardAtom, actor: str | None = None) -> str:
    if atom.kind == "flag":
        return f"not flg_{atom.name}" if atom.negated else f"flg_{atom.name}"
    if atom.kind == "actor_cmp":
        assert actor is not None
        return f"rec_{atom.name} {atom.op} u_{actor}"
    if atom.kind == "slot_cmp":
        if atom.rhs_kind in ("none", "user"):
            return f"rec_{atom.name} {atom.op} u_{atom.target}"
        eq_disj = " or ".join(f"(rec_{atom.name}==u_{v} and rec_{atom.target}==u_{v})" for v in atom.choices)
        return f"({eq_disj})" if atom.op == "==" else f"(not ({eq_disj}))"
    if atom.kind == "has_role":
        if not atom.choices:
            return "true" if atom.negated else "false"
        if atom.negated:
            return "(" + " and ".join(f"rec_{atom.name}!=u_{u}" for u in atom.choices) + ")"
        return "(" + " or ".join(f"rec_{atom.name}==u_{u}" for u in atom.choices) + ")"
    op_str = atom.op
    return f"cnt_{atom.name} {op_str} {atom.rhs}"


def _xry_guard(atoms: tuple[GuardAtom, ...], actor: str | None = None) -> str:
    if not atoms:
        return "true"
    return " and ".join(_xry_atom(a, actor) for a in atoms)


def _emit_user_transitions(
    spec: FlowSpec, denied_pairs: set[tuple[str, str]], lines: list[str]
) -> None:
    """Emit user-expanded `.xry` actions (one per eligible user, deny-overrides)."""
    for tr in spec.transitions:
        allowed_roles = set(tr.roles)
        eligible = [u for u in spec.users if set(spec.user_roles[u]) & allowed_roles]
        if not eligible:
            lines.append(f"action act_{tr.name}: false => true")
            continue
        for u in eligible:
            uroles = spec.user_roles[u]
            act_name = f"act_{len(tr.name)}_{tr.name}__{u}"
            if (u, tr.name) in denied_pairs or any((r, tr.name) in denied_pairs for r in uroles):
                lines.append(f"action {act_name}: false => true")
                continue
            ug = [f"wf_state==st_{tr.src}"]
            if tr.guard:
                ug.extend(_xry_atom(a, actor=u) for a in tr.guard)
            for uc in tr.incs:
                ucmax = spec.counters[uc]
                ug.append(f"cnt_{uc} < {ucmax}")
            guard_expr = " and ".join(ug)

            ue = [f"next.wf_state==st_{tr.dst}"]
            for uf in tr.sets:
                ue.append(f"next.flg_{uf}")
            for uf in tr.clears:
                ue.append(f"not next.flg_{uf}")
            for uc in tr.incs:
                ue.append(f"next.cnt_{uc} == cnt_{uc} + 1")
            for uc in tr.resets:
                ue.append(f"next.cnt_{uc} == 0")
            for us in tr.records:
                ue.append(f"next.rec_{us}==u_{u}")
            for us in tr.clear_records:
                ue.append(f"next.rec_{us}==u_none")
            eff_expr = " and ".join(ue)
            lines.append(f"action {act_name}: {guard_expr} => {eff_expr}")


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
    for s in spec.records:
        vals = " | ".join(["u_none", *(f"u_{u}" for u in spec.users)])
        lines.append(f"enum rec_{s} = {vals}")

    lines.append(f"init wf_state==st_{spec.initial}")
    for f in spec.flags:
        lines.append(f"init not flg_{f}")
    for cname in spec.counters:
        lines.append(f"init cnt_{cname}==0")
    for s in spec.records:
        lines.append(f"init rec_{s}==u_none")

    for ag in spec.assumes:
        lines.append(f"rule {_xry_guard(ag)}")

    denied_pairs = set(spec.denies)
    if not spec.transitions:
        lines.append("trans false")
    elif spec.users:
        _emit_user_transitions(spec, denied_pairs, lines)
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

    for s1, s2 in spec.separates:
        disj = " or ".join(f"(rec_{s1}==u_{u} and rec_{s2}==u_{u})" for u in spec.users)
        lines.append(f"forbid {disj}")

    return "\n".join(lines) + "\n"
