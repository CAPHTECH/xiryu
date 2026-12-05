"""Independent explicit-state BFS semantic oracle for `.aflow` (approval_flow DSL)."""
from __future__ import annotations

import collections
import re

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_RE = re.compile(r"^(0|[1-9][0-9]*)$")
_CMP_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(<=|>=|==|!=|<|>)\s*(-?[0-9]+)$")
_TR_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*->\s*([A-Za-z_][A-Za-z0-9_]*)\s+by\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+(.*))?$"
)
_CLAUSE_KW = ("when", "set", "clear", "inc", "reset")


def _eval_cmp(lhs: int, op: str, rhs: int) -> bool:
    if op == "==":
        return lhs == rhs
    if op == "!=":
        return lhs != rhs
    if op == "<":
        return lhs < rhs
    if op == "<=":
        return lhs <= rhs
    if op == ">":
        return lhs > rhs
    if op == ">=":
        return lhs >= rhs
    raise ValueError(f"unsupported comparison operator {op!r}")


def _parse_ident_list(raw: str, what: str) -> list[str]:
    out = [p.strip() for p in raw.split(",")]
    if not out or any(not _IDENT_RE.fullmatch(x) for x in out):
        raise ValueError(f"invalid {what} list: {raw!r}")
    if len(set(out)) != len(out):
        raise ValueError(f"duplicate identifier in {what} list: {raw!r}")
    return out


def _parse_guard(expr: str, flags: set[str], counters: dict[str, int]) -> list[tuple]:
    parts = [p.strip() for p in re.split(r"\s+and\s+", expr.strip())]
    if not parts or any(not p for p in parts):
        raise ValueError(f"empty guard in {expr!r}")
    parsed: list[tuple] = []
    for p in parts:
        if p.startswith("!"):
            fn = p[1:].strip()
            if fn not in flags:
                raise ValueError(f"unknown flag {fn!r}")
            parsed.append(("flag", fn, False))
        else:
            m = _CMP_RE.fullmatch(p)
            if m:
                cn, op, v_s = m.group(1), m.group(2), m.group(3)
                if cn not in counters:
                    raise ValueError(f"unknown counter {cn!r}")
                v = int(v_s)
                if v < 0 or v > counters[cn]:
                    raise ValueError(f"counter value {v} outside 0..{counters[cn]}")
                parsed.append(("cmp", cn, op, v))
            elif p in flags:
                parsed.append(("flag", p, True))
            else:
                raise ValueError(f"invalid guard term {p!r}")
    return parsed


def _check_guard(
    guard: list[tuple], flag_vals: dict[str, bool], cnt_vals: dict[str, int]
) -> bool:
    for item in guard:
        if item[0] == "flag":
            if flag_vals[item[1]] != item[2]:
                return False
        else:
            _, cn, op, rhs = item
            if not _eval_cmp(cnt_vals[cn], op, rhs):
                return False
    return True


def evaluate(text: str) -> dict:
    """Explicitly parse and BFS-evaluate an `.aflow` spec up to its horizon."""
    if "\r" in text:
        raise ValueError("CR characters not allowed")

    horizon = 5
    horizon_seen = False
    states: list[str] | None = None
    initial: str | None = None
    roles: list[str] | None = None
    flags: list[str] = []
    flags_seen = False
    counters: dict[str, int] = {}
    assume_exprs: list[str] = []
    deny_exprs: list[tuple[str, str]] = []
    tr_exprs: list[str] = []
    fs_exprs: list[str] = []
    ff_exprs: list[str] = []
    rb_exprs: list[str] = []

    for ln, raw in enumerate(text.split("\n"), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("horizon "):
            if horizon_seen:
                raise ValueError(f"line {ln}: duplicate horizon")
            s = line[8:].strip()
            if not _INT_RE.fullmatch(s) or not (0 <= int(s) <= 12):
                raise ValueError(f"line {ln}: invalid horizon {s!r}")
            horizon = int(s)
            horizon_seen = True
        elif line.startswith("states "):
            if states is not None:
                raise ValueError(f"line {ln}: duplicate states")
            states = _parse_ident_list(line[7:], "states")
            if not (2 <= len(states) <= 16):
                raise ValueError(f"line {ln}: states count out of range")
        elif line.startswith("initial "):
            if initial is not None:
                raise ValueError(f"line {ln}: duplicate initial")
            s = line[8:].strip()
            if not _IDENT_RE.fullmatch(s):
                raise ValueError(f"line {ln}: invalid initial {s!r}")
            initial = s
        elif line.startswith("roles "):
            if roles is not None:
                raise ValueError(f"line {ln}: duplicate roles")
            roles = _parse_ident_list(line[6:], "roles")
            if not (1 <= len(roles) <= 8):
                raise ValueError(f"line {ln}: roles count out of range")
        elif line.startswith("flags "):
            if flags_seen:
                raise ValueError(f"line {ln}: duplicate flags")
            flags = _parse_ident_list(line[6:], "flags")
            if len(flags) > 16:
                raise ValueError(f"line {ln}: too many flags")
            flags_seen = True
        elif line.startswith("counter "):
            toks = line[8:].strip().split()
            if len(toks) != 2 or not _IDENT_RE.fullmatch(toks[0]) or not _INT_RE.fullmatch(toks[1]):
                raise ValueError(f"line {ln}: bad counter syntax")
            cmax = int(toks[1])
            if not (1 <= cmax <= 10) or toks[0] in counters:
                raise ValueError(f"line {ln}: invalid counter {toks!r}")
            counters[toks[0]] = cmax
        elif line.startswith("assume "):
            body = line[7:].strip()
            if not body:
                raise ValueError(f"line {ln}: empty assume")
            assume_exprs.append(body)
        elif line.startswith("deny "):
            toks = line[5:].strip().split()
            if len(toks) != 2 or not all(_IDENT_RE.fullmatch(t) for t in toks):
                raise ValueError(f"line {ln}: bad deny syntax")
            deny_exprs.append((toks[0], toks[1]))
        elif line.startswith("transition "):
            tr_exprs.append(line[11:].strip())
        elif line.startswith("forbid_state "):
            fs_exprs.append(line[13:].strip())
        elif line.startswith("forbid_flag "):
            ff_exprs.append(line[12:].strip())
        elif line.startswith("require_before "):
            rb_exprs.append(line[15:].strip())
        else:
            raise ValueError(f"line {ln}: unknown directive {line!r}")

    if states is None or initial is None or roles is None:
        raise ValueError("missing required states/initial/roles declaration")
    if initial not in states:
        raise ValueError(f"initial state {initial!r} undeclared")
    flag_set = set(flags)
    if flag_set & set(counters):
        raise ValueError("flag/counter name collision")

    state_set = set(states)
    role_set = set(roles)
    assumes = [_parse_guard(e, flag_set, counters) for e in assume_exprs]

    parsed_trs = []
    tr_names: set[str] = set()
    for body in tr_exprs:
        m = _TR_RE.fullmatch(body)
        if not m:
            raise ValueError(f"malformed transition: {body!r}")
        tname, src, dst, role, tail = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5) or ""
        if tname in tr_names or src not in state_set or dst not in state_set or role not in role_set:
            raise ValueError(f"invalid transition header in {body!r}")
        tr_names.add(tname)

        clauses: dict[str, list[str]] = {}
        cur: str | None = None
        for tok in tail.split():
            if tok in _CLAUSE_KW:
                if tok in clauses:
                    raise ValueError(f"duplicate clause {tok!r} in {tname!r}")
                cur = tok
                clauses[cur] = []
            else:
                if cur is None:
                    raise ValueError(f"unexpected token {tok!r} in {tname!r}")
                clauses[cur].append(tok)
        for kw, toks in clauses.items():
            if not toks:
                raise ValueError(f"empty clause {kw!r} in {tname!r}")

        guard = _parse_guard(" ".join(clauses["when"]), flag_set, counters) if "when" in clauses else []
        sets = _parse_ident_list(" ".join(clauses["set"]), "set") if "set" in clauses else []
        clears = _parse_ident_list(" ".join(clauses["clear"]), "clear") if "clear" in clauses else []
        incs = _parse_ident_list(" ".join(clauses["inc"]), "inc") if "inc" in clauses else []
        resets = _parse_ident_list(" ".join(clauses["reset"]), "reset") if "reset" in clauses else []

        if any(f not in flag_set for f in sets + clears) or (set(sets) & set(clears)):
            raise ValueError(f"invalid set/clear flags in {tname!r}")
        if any(c not in counters for c in incs + resets) or (set(incs) & set(resets)):
            raise ValueError(f"invalid inc/reset counters in {tname!r}")

        parsed_trs.append((tname, src, dst, role, guard, sets, clears, incs, resets))

    denied = set()
    for r, tn in deny_exprs:
        if r not in role_set or tn not in tr_names:
            raise ValueError(f"unknown role/transition in deny {r} {tn}")
        denied.add((r, tn))

    forbidden_checks = []
    for body in fs_exprs:
        if " when " in body:
            st_s, g_s = body.split(" when ", 1)
            g = _parse_guard(g_s, flag_set, counters)
        else:
            st_s, g = body, []
        st = st_s.strip()
        if st not in state_set:
            raise ValueError(f"unknown forbid_state {st!r}")
        forbidden_checks.append(("state", st, g))

    for body in ff_exprs:
        if " when " in body:
            fl_s, g_s = body.split(" when ", 1)
            g = _parse_guard(g_s, flag_set, counters)
        else:
            fl_s, g = body, []
        fl = fl_s.strip()
        if fl not in flag_set:
            raise ValueError(f"unknown forbid_flag {fl!r}")
        forbidden_checks.append(("flag", fl, g))

    for body in rb_exprs:
        toks = body.split()
        if len(toks) != 2 or ":" not in toks[0]:
            raise ValueError(f"bad require_before {body!r}")
        kind, target = toks[0].split(":", 1)
        req = toks[1].strip()
        if req not in flag_set:
            raise ValueError(f"unknown require_before flag {req!r}")
        if kind == "state":
            if target not in state_set:
                raise ValueError(f"unknown require_before state {target!r}")
            forbidden_checks.append(("state", target, [("flag", req, False)]))
        elif kind == "flag":
            if target not in flag_set:
                raise ValueError(f"unknown require_before flag {target!r}")
            forbidden_checks.append(("flag", target, [("flag", req, False)]))
        else:
            raise ValueError(f"unknown require_before kind {kind!r}")

    if not forbidden_checks:
        raise ValueError("no safety property declared")

    flag_order = tuple(flags)
    cnt_order = tuple(counters.keys())

    def encode_state(st: str, fdict: dict[str, bool], cdict: dict[str, int]) -> tuple:
        return (st, tuple(fdict[f] for f in flag_order), tuple(cdict[c] for c in cnt_order))

    def decode_state(key: tuple) -> tuple[str, dict[str, bool], dict[str, int]]:
        st, fb, cv = key
        return st, dict(zip(flag_order, fb)), dict(zip(cnt_order, cv))

    def assumes_hold(fdict: dict[str, bool], cdict: dict[str, int]) -> bool:
        return all(_check_guard(ag, fdict, cdict) for ag in assumes)

    def is_forbidden(st: str, fdict: dict[str, bool], cdict: dict[str, int]) -> bool:
        for kind, target, g in forbidden_checks:
            if kind == "state":
                if st == target and _check_guard(g, fdict, cdict):
                    return True
            else:
                if fdict[target] and _check_guard(g, fdict, cdict):
                    return True
        return False

    init_flags = {f: False for f in flag_order}
    init_cnts = {c: 0 for c in cnt_order}
    if not assumes_hold(init_flags, init_cnts):
        return {"status": "VACUOUS", "states_explored": 0}

    init_key = encode_state(initial, init_flags, init_cnts)
    best_depth = {init_key: 0}
    queue = collections.deque([(init_key, 0)])

    while queue:
        key, depth = queue.popleft()
        st, fdict, cdict = decode_state(key)
        if is_forbidden(st, fdict, cdict):
            return {"status": "VIOLATION", "states_explored": len(best_depth), "violation_depth": depth}
        if depth >= horizon:
            continue

        for tname, src, dst, role, guard, sets, clears, incs, resets in parsed_trs:
            if (role, tname) in denied or st != src:
                continue
            if not _check_guard(guard, fdict, cdict):
                continue
            if any(cdict[c] >= counters[c] for c in incs):
                continue

            nf = dict(fdict)
            for f in sets:
                nf[f] = True
            for f in clears:
                nf[f] = False
            nc = dict(cdict)
            for c in incs:
                nc[c] += 1
            for c in resets:
                nc[c] = 0

            if not assumes_hold(nf, nc):
                continue

            nkey = encode_state(dst, nf, nc)
            nd = depth + 1
            if nkey not in best_depth or nd < best_depth[nkey]:
                best_depth[nkey] = nd
                queue.append((nkey, nd))

    return {"status": "VERIFIED", "states_explored": len(best_depth)}
