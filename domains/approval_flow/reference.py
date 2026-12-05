"""Independent explicit-state BFS semantic oracle for `.aflow` (approval_flow DSL).

Implemented from scratch directly from `spec.md` using a character-level lexer and
recursive-descent parser (no regular expressions, no imports from compiler internals).
"""
from __future__ import annotations

import collections

_CLAUSE_KEYWORDS = frozenset({"when", "set", "clear", "inc", "reset"})
_CMP_OPS = frozenset({"==", "!=", "<", "<=", ">", ">="})


def _is_ident_start(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ch == "_"


def _is_ident_cont(ch: str) -> bool:
    return _is_ident_start(ch) or ("0" <= ch <= "9")


def _tokenize_line(line: str, line_no: int) -> list[tuple[str, object]]:
    """Character-by-character lexer for one logical `.aflow` line."""
    tokens: list[tuple[str, object]] = []
    n = len(line)
    i = 0
    while i < n:
        ch = line[i]
        if ch in (" ", "\t"):
            i += 1
            continue
        if ch == ":":
            tokens.append(("COLON", ":"))
            i += 1
        elif ch == ",":
            tokens.append(("COMMA", ","))
            i += 1
        elif ch == "-" and i + 1 < n and line[i + 1] == ">":
            tokens.append(("ARROW", "->"))
            i += 2
        elif ch == "!":
            if i + 1 < n and line[i + 1] == "=":
                tokens.append(("OP", "!="))
                i += 2
            else:
                tokens.append(("BANG", "!"))
                i += 1
        elif ch in ("=", "<", ">"):
            if i + 1 < n and line[i + 1] == "=":
                tokens.append(("OP", ch + "="))
                i += 2
            elif ch == "=":
                raise ValueError(f"line {line_no}: unexpected '=' (expected '==')")
            else:
                tokens.append(("OP", ch))
                i += 1
        elif ch == "-" and i + 1 < n and ("0" <= line[i + 1] <= "9"):
            j = i + 1
            while j < n and ("0" <= line[j] <= "9"):
                j += 1
            tokens.append(("INT", int(line[i:j])))
            i = j
        elif "0" <= ch <= "9":
            j = i
            while j < n and ("0" <= line[j] <= "9"):
                j += 1
            raw_num = line[i:j]
            if len(raw_num) > 1 and raw_num.startswith("0"):
                raise ValueError(f"line {line_no}: leading zeros in integer {raw_num!r}")
            tokens.append(("INT", int(raw_num)))
            i = j
        elif _is_ident_start(ch):
            j = i + 1
            while j < n and _is_ident_cont(line[j]):
                j += 1
            tokens.append(("IDENT", line[i:j]))
            i = j
        else:
            raise ValueError(f"line {line_no}: unexpected character {ch!r}")
    return tokens


class _TokenCursor:
    def __init__(self, tokens: list[tuple[str, object]], line_no: int):
        self.tokens = tokens
        self.pos = 0
        self.line_no = line_no

    def has_more(self) -> bool:
        return self.pos < len(self.tokens)

    def peek(self) -> tuple[str, object] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def next(self) -> tuple[str, object]:
        if self.pos >= len(self.tokens):
            raise ValueError(f"line {self.line_no}: unexpected end of line")
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def expect_ident(self, what: str) -> str:
        kind, val = self.next()
        if kind != "IDENT":
            raise ValueError(f"line {self.line_no}: expected {what} identifier, got {kind} {val!r}")
        return str(val)

    def expect_int(self, what: str) -> int:
        kind, val = self.next()
        if kind != "INT":
            raise ValueError(f"line {self.line_no}: expected {what} integer, got {kind} {val!r}")
        return int(val)

    def expect_kind(self, expected_kind: str) -> object:
        kind, val = self.next()
        if kind != expected_kind:
            raise ValueError(f"line {self.line_no}: expected {expected_kind}, got {kind} {val!r}")
        return val

    def expect_eol(self) -> None:
        if self.has_more():
            kind, val = self.peek()
            raise ValueError(f"line {self.line_no}: unexpected trailing token {val!r}")

    def parse_csv_idents(self, what: str) -> list[str]:
        items: list[str] = []
        first = self.expect_ident(what)
        items.append(first)
        while self.peek() == ("COMMA", ","):
            self.next()
            nxt = self.expect_ident(what)
            if nxt in items:
                raise ValueError(f"line {self.line_no}: duplicate {what} {nxt!r}")
            items.append(nxt)
        return items


def _parse_guard_tokens(
    cur: _TokenCursor, flags: set[str], counters: dict[str, int], stop_at_clauses: bool = False
) -> list[tuple]:
    atoms: list[tuple] = []
    while True:
        tok = cur.peek()
        if tok is None:
            raise ValueError(f"line {cur.line_no}: expected guard atom")
        if tok[0] == "BANG":
            cur.next()
            fname = cur.expect_ident("flag")
            if fname not in flags:
                raise ValueError(f"line {cur.line_no}: undeclared flag {fname!r}")
            atoms.append(("flag", fname, False))
        elif tok[0] == "IDENT":
            name = cur.expect_ident("flag or counter")
            nxt = cur.peek()
            if nxt is not None and nxt[0] == "OP":
                op = str(cur.next()[1])
                if op not in _CMP_OPS:
                    raise ValueError(f"line {cur.line_no}: invalid comparison op {op!r}")
                rhs = cur.expect_int("counter comparison bound")
                if name not in counters:
                    raise ValueError(f"line {cur.line_no}: undeclared counter {name!r}")
                cmax = counters[name]
                if rhs < 0 or rhs > cmax:
                    raise ValueError(f"line {cur.line_no}: value {rhs} outside 0..{cmax}")
                atoms.append(("cmp", name, op, rhs))
            else:
                if name not in flags:
                    raise ValueError(f"line {cur.line_no}: undeclared flag {name!r}")
                atoms.append(("flag", name, True))
        else:
            raise ValueError(f"line {cur.line_no}: invalid guard token {tok!r}")

        nxt = cur.peek()
        if nxt == ("IDENT", "and"):
            cur.next()
            continue
        if stop_at_clauses and nxt is not None and nxt[0] == "IDENT" and nxt[1] in _CLAUSE_KEYWORDS:
            break
        break
    return atoms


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
    """Parse `.aflow` via recursive descent from `spec.md` and evaluate via BFS."""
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

    raw_assumes: list[_TokenCursor] = []
    raw_denies: list[tuple[int, str, str]] = []
    raw_transitions: list[_TokenCursor] = []
    raw_fs: list[_TokenCursor] = []
    raw_ff: list[_TokenCursor] = []
    raw_rb: list[tuple[int, str, str, str]] = []

    for line_no, raw in enumerate(text.split("\n"), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = _tokenize_line(stripped, line_no)
        cur = _TokenCursor(tokens, line_no)
        kw = cur.expect_ident("directive keyword")

        if kw == "horizon":
            if horizon_seen:
                raise ValueError(f"line {line_no}: duplicate horizon")
            h = cur.expect_int("horizon")
            cur.expect_eol()
            if h < 0 or h > 12:
                raise ValueError(f"line {line_no}: horizon {h} outside 0..12")
            horizon = h
            horizon_seen = True
        elif kw == "states":
            if states is not None:
                raise ValueError(f"line {line_no}: duplicate states")
            states = cur.parse_csv_idents("state")
            cur.expect_eol()
            if not (2 <= len(states) <= 16):
                raise ValueError(f"line {line_no}: states count {len(states)} outside 2..16")
        elif kw == "initial":
            if initial is not None:
                raise ValueError(f"line {line_no}: duplicate initial")
            initial = cur.expect_ident("initial state")
            cur.expect_eol()
        elif kw == "roles":
            if roles is not None:
                raise ValueError(f"line {line_no}: duplicate roles")
            roles = cur.parse_csv_idents("role")
            cur.expect_eol()
            if not (1 <= len(roles) <= 8):
                raise ValueError(f"line {line_no}: roles count {len(roles)} outside 1..8")
        elif kw == "flags":
            if flags_seen:
                raise ValueError(f"line {line_no}: duplicate flags")
            flags = cur.parse_csv_idents("flag")
            cur.expect_eol()
            if len(flags) > 16:
                raise ValueError(f"line {line_no}: flags count {len(flags)} > 16")
            flags_seen = True
        elif kw == "counter":
            cname = cur.expect_ident("counter name")
            cmax = cur.expect_int("counter max")
            cur.expect_eol()
            if not (1 <= cmax <= 10) or cname in counters:
                raise ValueError(f"line {line_no}: invalid counter {cname!r} max={cmax}")
            counters[cname] = cmax
        elif kw == "assume":
            if not cur.has_more():
                raise ValueError(f"line {line_no}: empty assume")
            raw_assumes.append(cur)
        elif kw == "deny":
            role = cur.expect_ident("role")
            tname = cur.expect_ident("transition")
            cur.expect_eol()
            raw_denies.append((line_no, role, tname))
        elif kw == "transition":
            raw_transitions.append(cur)
        elif kw == "forbid_state":
            raw_fs.append(cur)
        elif kw == "forbid_flag":
            raw_ff.append(cur)
        elif kw == "require_before":
            kind = cur.expect_ident("target kind")
            cur.expect_kind("COLON")
            target = cur.expect_ident("target name")
            req_flag = cur.expect_ident("required flag")
            cur.expect_eol()
            raw_rb.append((line_no, kind, target, req_flag))
        else:
            raise ValueError(f"line {line_no}: unrecognized directive {kw!r}")

    if states is None or initial is None or roles is None:
        raise ValueError("missing required states/initial/roles declaration")
    if initial not in states:
        raise ValueError(f"initial state {initial!r} undeclared")
    flag_set = set(flags)
    if flag_set & set(counters):
        raise ValueError("flag/counter name collision")
    state_set = set(states)
    role_set = set(roles)

    assumes: list[list[tuple]] = []
    for cur in raw_assumes:
        g = _parse_guard_tokens(cur, flag_set, counters)
        cur.expect_eol()
        assumes.append(g)

    parsed_trs = []
    tr_names: set[str] = set()
    for cur in raw_transitions:
        ln = cur.line_no
        tname = cur.expect_ident("transition name")
        cur.expect_kind("COLON")
        src = cur.expect_ident("source state")
        cur.expect_kind("ARROW")
        dst = cur.expect_ident("target state")
        by_kw = cur.expect_ident("'by'")
        if by_kw != "by":
            raise ValueError(f"line {ln}: expected 'by', got {by_kw!r}")
        role = cur.expect_ident("role")
        if tname in tr_names or src not in state_set or dst not in state_set or role not in role_set:
            raise ValueError(f"line {ln}: invalid transition {tname!r}")
        tr_names.add(tname)

        seen_clauses: set[str] = set()
        guard: list[tuple] = []
        sets: list[str] = []
        clears: list[str] = []
        incs: list[str] = []
        resets: list[str] = []

        while cur.has_more():
            ckw = cur.expect_ident("transition clause keyword")
            if ckw not in _CLAUSE_KEYWORDS:
                raise ValueError(f"line {ln}: unknown transition clause {ckw!r}")
            if ckw in seen_clauses:
                raise ValueError(f"line {ln}: duplicate transition clause {ckw!r}")
            seen_clauses.add(ckw)
            if ckw == "when":
                guard = _parse_guard_tokens(cur, flag_set, counters, stop_at_clauses=True)
            elif ckw == "set":
                sets = cur.parse_csv_idents("flag")
            elif ckw == "clear":
                clears = cur.parse_csv_idents("flag")
            elif ckw == "inc":
                incs = cur.parse_csv_idents("counter")
            elif ckw == "reset":
                resets = cur.parse_csv_idents("counter")

        if any(f not in flag_set for f in sets + clears) or (set(sets) & set(clears)):
            raise ValueError(f"line {ln}: invalid set/clear flags in {tname!r}")
        if any(c not in counters for c in incs + resets) or (set(incs) & set(resets)):
            raise ValueError(f"line {ln}: invalid inc/reset counters in {tname!r}")

        parsed_trs.append((tname, src, dst, role, guard, sets, clears, incs, resets))

    denied: set[tuple[str, str]] = set()
    for ln, role, tname in raw_denies:
        if role not in role_set or tname not in tr_names:
            raise ValueError(f"line {ln}: unknown role/transition in deny {role} {tname}")
        denied.add((role, tname))

    forbidden_checks: list[tuple[str, str, list[tuple]]] = []
    for cur in raw_fs:
        st = cur.expect_ident("forbid_state target")
        if st not in state_set:
            raise ValueError(f"line {cur.line_no}: unknown forbid_state {st!r}")
        g: list[tuple] = []
        if cur.has_more():
            wkw = cur.expect_ident("'when'")
            if wkw != "when":
                raise ValueError(f"line {cur.line_no}: expected 'when', got {wkw!r}")
            g = _parse_guard_tokens(cur, flag_set, counters)
        cur.expect_eol()
        forbidden_checks.append(("state", st, g))

    for cur in raw_ff:
        fl = cur.expect_ident("forbid_flag target")
        if fl not in flag_set:
            raise ValueError(f"line {cur.line_no}: unknown forbid_flag {fl!r}")
        g = []
        if cur.has_more():
            wkw = cur.expect_ident("'when'")
            if wkw != "when":
                raise ValueError(f"line {cur.line_no}: expected 'when', got {wkw!r}")
            g = _parse_guard_tokens(cur, flag_set, counters)
        cur.expect_eol()
        forbidden_checks.append(("flag", fl, g))

    for ln, kind, target, req in raw_rb:
        if req not in flag_set:
            raise ValueError(f"line {ln}: unknown require_before flag {req!r}")
        if kind == "state":
            if target not in state_set:
                raise ValueError(f"line {ln}: unknown require_before state {target!r}")
            forbidden_checks.append(("state", target, [("flag", req, False)]))
        elif kind == "flag":
            if target not in flag_set:
                raise ValueError(f"line {ln}: unknown require_before flag {target!r}")
            forbidden_checks.append(("flag", target, [("flag", req, False)]))
        else:
            raise ValueError(f"line {ln}: unknown require_before kind {kind!r}")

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
