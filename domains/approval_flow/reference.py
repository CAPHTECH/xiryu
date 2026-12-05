"""Independent explicit-state BFS semantic oracle for `.aflow` (approval_flow DSL).

Implemented from scratch directly from `spec.md` using a character-level lexer and
recursive-descent parser (no regular expressions, no imports from compiler internals).

Two entry points share the parser `_parse_program`:
- `evaluate(text)`: explicit-state BFS verdict (the per-spec cross-check oracle).
- `semantics(text)`: the symbolic 1-step semantics (state variables, Init, Assume, one relation
  per transition, Bad, horizon) that `check --domain` compares, obligation by obligation, with
  the translator's `.xry` (per-instance translation validation, DRAT-certified).
"""
from __future__ import annotations

import collections

_CLAUSE_KEYWORDS = frozenset({"when", "set", "clear", "inc", "reset"})
_CMP_OPS = frozenset({"==", "!=", "<", "<=", ">", ">="})

SEMANTIC_MUTANTS: dict[str, str] = {
    "M01-tr-drop-when": "ignore transition `when` guards",
    "M02-tr-drop-set": "ignore transition `set` flag effects",
    "M03-tr-drop-clear": "ignore transition `clear` flag effects",
    "M04-tr-drop-inc": "ignore transition `inc` counter increments",
    "M05-tr-drop-reset": "ignore transition `reset` counter resets",
    "M06-tr-drop-inc-bound": "allow `inc` at counter max (saturating instead of blocking transition)",
    "M07-deny-drop": "ignore `deny` RBAC directives",
    "M08-deny-ignore-role": "apply `deny` to any role on the named transition",
    "M09-assume-drop": "ignore `assume` constraints completely",
    "M10-assume-init-only": "check `assume` only at step 0, not on transition targets",
    "M11-prop-drop-forbid-state": "ignore `forbid_state` properties",
    "M12-prop-drop-forbid-flag": "ignore `forbid_flag` properties",
    "M13-prop-drop-require-before": "ignore `require_before` properties",
    "M14-prop-drop-forbid-state-guard": "ignore `when` guards on `forbid_state`",
    "M15-prop-drop-forbid-flag-guard": "ignore `when` guards on `forbid_flag`",
    "M16-prop-forbid-guard-first-atom": "keep only the first atom of property `when` guards",
    "M17-cmp-eq-to-le": "weaken guard comparison `==` to `<=`",
    "M18-cmp-ne-always-true": "weaken guard comparison `!=` to always true",
    "M19-cmp-lt-to-le": "weaken guard comparison `<` to `<=`",
    "M20-cmp-le-to-lt": "strengthen guard comparison `<=` to `<`",
    "M21-cmp-gt-to-ge": "weaken guard comparison `>` to `>=`",
    "M22-cmp-ge-to-gt": "strengthen guard comparison `>=` to `>`",
    "M23-horizon-short": "reduce effective `horizon` by 1",
    "M24-init-state-free": "leave initial workflow state unconstrained across all declared states",
    "M25-init-flag-free": "allow initial boolean flags to start true",
    "M26-init-counter-free": "allow initial counters to start non-zero",
    "M27-frame-flag-drop": "allow unmodified boolean flags to change value across transitions",
    "M28-frame-counter-drop": "allow unmodified integer counters to change value across transitions",
    # List positions (1st-only / drop-last)
    "M29-pos-set-first-only": "apply only the first item in multi-item `set` clauses",
    "M30-pos-set-drop-last": "drop the last item in multi-item `set` clauses",
    "M31-pos-clear-first-only": "apply only the first item in multi-item `clear` clauses",
    "M32-pos-clear-drop-last": "drop the last item in multi-item `clear` clauses",
    "M33-pos-inc-first-only": "apply only the first item in multi-item `inc` clauses",
    "M34-pos-inc-drop-last": "drop the last item in multi-item `inc` clauses",
    "M35-pos-reset-first-only": "apply only the first item in multi-item `reset` clauses",
    "M36-pos-reset-drop-last": "drop the last item in multi-item `reset` clauses",
    "M37-pos-deny-first-only": "apply only the first `deny` directive",
    "M38-pos-deny-drop-last": "drop the last `deny` directive when multiple exist",
    "M39-pos-assume-first-only": "apply only the first `assume` directive",
    "M40-pos-assume-drop-last": "drop the last `assume` directive when multiple exist",
    "M41-pos-prop-guard-drop-last": "drop the last atom in multi-atom property `when` guards",
    "M42-pos-tr-guard-first-only": "keep only the first atom in transition `when` guards",
    "M43-pos-tr-guard-drop-last": "drop the last atom in multi-atom transition `when` guards",
    "M44-pos-props-first-only": "check only the first declared property",
    "M45-pos-props-drop-last": "drop the last declared property when multiple exist",
    # Context / depth restrictions
    "M46-ctx-fs-skip-depth0": "skip `forbid_state` check at step 0",
    "M47-ctx-rb-state-skip-depth0": "skip `require_before state:` check at step 0",
    "M48-ctx-fs-skip-in-initial": "skip `forbid_state` while state equals initial state",
    "M49-ctx-ff-skip-in-initial": "skip `forbid_flag` while state equals initial state",
    "M50-ctx-rb-state-skip-in-initial": "skip `require_before state:` while state equals initial state",
    "M51-ctx-rb-flag-skip-in-initial": "skip `require_before flag:` while state equals initial state",
    "M52-ctx-fs-skip-final-depth": "skip `forbid_state` at step == horizon",
    "M53-ctx-ff-skip-final-depth": "skip `forbid_flag` at step == horizon",
    "M54-ctx-rb-state-skip-final-depth": "skip `require_before state:` at step == horizon",
    "M55-ctx-rb-flag-skip-final-depth": "skip `require_before flag:` at step == horizon",
    "M56-ctx-tr-disable-self-loop": "disable transitions with src == dst (self-loops)",
    "M57-ctx-tr-disable-from-initial": "disable transitions leaving initial state",
    # Counter boundary values
    "M58-val-cmp-flip-at-zero": "invert counter comparison result when counter == 0",
    "M59-val-cmp-flip-at-max": "invert counter comparison result when counter == max",
}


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


def _eval_cmp(lhs: int, op: str, rhs: int, cmax: int = 0, mutant: str | None = None) -> bool:
    if mutant == "M17-cmp-eq-to-le" and op == "==":
        res = lhs <= rhs
    elif mutant == "M18-cmp-ne-always-true" and op == "!=":
        res = True
    elif mutant == "M19-cmp-lt-to-le" and op == "<":
        res = lhs <= rhs
    elif mutant == "M20-cmp-le-to-lt" and op == "<=":
        res = lhs < rhs
    elif mutant == "M21-cmp-gt-to-ge" and op == ">":
        res = lhs >= rhs
    elif mutant == "M22-cmp-ge-to-gt" and op == ">=":
        res = lhs > rhs
    elif op == "==":
        res = lhs == rhs
    elif op == "!=":
        res = lhs != rhs
    elif op == "<":
        res = lhs < rhs
    elif op == "<=":
        res = lhs <= rhs
    elif op == ">":
        res = lhs > rhs
    elif op == ">=":
        res = lhs >= rhs
    else:
        raise ValueError(f"unsupported comparison operator {op!r}")

    if mutant == "M58-val-cmp-flip-at-zero" and lhs == 0:
        return not res
    if mutant == "M59-val-cmp-flip-at-max" and lhs == cmax:
        return not res
    return res


def _check_guard(
    guard: list[tuple],
    flag_vals: dict[str, bool],
    cnt_vals: dict[str, int],
    counters: dict[str, int] | None = None,
    mutant: str | None = None,
) -> bool:
    for item in guard:
        if item[0] == "flag":
            if flag_vals[item[1]] != item[2]:
                return False
        else:
            _, cn, op, rhs = item
            cmax = counters[cn] if counters is not None else 0
            if not _eval_cmp(cnt_vals[cn], op, rhs, cmax, mutant):
                return False
    return True


def _witness_path(
    key: tuple,
    parent: dict,
    flag_order: tuple[str, ...],
    cnt_order: tuple[str, ...],
) -> list[dict]:
    """Rebuild the BFS path to `key` as domain-level steps (state, true flags, counters)."""
    chain: list[tuple[tuple, str | None, str | None]] = []
    cur: tuple | None = key
    while cur is not None:
        link = parent[cur]
        if link is None:
            chain.append((cur, None, None))
            break
        prev, tname, role = link
        chain.append((cur, tname, role))
        cur = prev
    chain.reverse()
    steps: list[dict] = []
    for i, (k, tname, role) in enumerate(chain):
        st, fb, cv = k
        step: dict = {"step": i}
        if tname is not None:
            step["transition"] = tname
            step["role"] = role
        step["state"] = st
        step["flags"] = [f for f, v in zip(flag_order, fb) if v]
        step["counters"] = dict(zip(cnt_order, cv))
        steps.append(step)
    return steps


def _parse_program(text: str) -> dict:
    """Parse `.aflow` text (character-level lexer + recursive descent, from `spec.md`).

    Shared by `evaluate` (explicit-state BFS) and `semantics` (symbolic 1-step semantics).
    Raises ValueError for every program `spec.md` declares invalid.
    """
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

    denied_list: list[tuple[str, str]] = []
    for ln, role, tname in raw_denies:
        if role not in role_set or tname not in tr_names:
            raise ValueError(f"line {ln}: unknown role/transition in deny {role} {tname}")
        denied_list.append((role, tname))

    forbidden_checks: list[tuple[str, str, str, list[tuple]]] = []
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
        forbidden_checks.append(("fs", "state", st, g))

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
        forbidden_checks.append(("ff", "flag", fl, g))

    for ln, kind, target, req in raw_rb:
        if req not in flag_set:
            raise ValueError(f"line {ln}: unknown require_before flag {req!r}")
        if kind == "state":
            if target not in state_set:
                raise ValueError(f"line {ln}: unknown require_before state {target!r}")
            forbidden_checks.append(("rb_state", "state", target, [("flag", req, False)]))
        elif kind == "flag":
            if target not in flag_set:
                raise ValueError(f"line {ln}: unknown require_before flag {target!r}")
            forbidden_checks.append(("rb_flag", "flag", target, [("flag", req, False)]))
        else:
            raise ValueError(f"line {ln}: unknown require_before kind {kind!r}")

    if not forbidden_checks:
        raise ValueError("no safety property declared")

    return {
        "horizon": horizon,
        "states": states,
        "initial": initial,
        "roles": roles,
        "flags": flags,
        "counters": counters,
        "assumes": assumes,
        "transitions": parsed_trs,
        "denies": denied_list,
        "checks": forbidden_checks,
    }


def evaluate(text: str, mutant: str | None = None) -> dict:
    """Parse `.aflow` via recursive descent from `spec.md` and evaluate via BFS."""
    if mutant is not None and mutant not in SEMANTIC_MUTANTS:
        raise ValueError(f"unknown semantic mutant {mutant!r}")
    prog = _parse_program(text)
    horizon = prog["horizon"]
    states = prog["states"]
    initial = prog["initial"]
    flags = prog["flags"]
    counters = prog["counters"]
    assumes = prog["assumes"]
    parsed_trs = prog["transitions"]
    denied_list = prog["denies"]
    forbidden_checks = prog["checks"]

    flag_order = tuple(flags)
    cnt_order = tuple(counters.keys())
    eff_horizon = max(0, horizon - 1) if mutant == "M23-horizon-short" else horizon

    eff_denied_list = denied_list
    if mutant == "M37-pos-deny-first-only":
        eff_denied_list = denied_list[:1]
    elif mutant == "M38-pos-deny-drop-last" and len(denied_list) >= 2:
        eff_denied_list = denied_list[:-1]
    denied = set(eff_denied_list)
    denied_names = {tn for _, tn in eff_denied_list}

    eff_assumes = assumes
    if mutant == "M39-pos-assume-first-only":
        eff_assumes = assumes[:1]
    elif mutant == "M40-pos-assume-drop-last" and len(assumes) >= 2:
        eff_assumes = assumes[:-1]

    eff_checks = forbidden_checks
    if mutant == "M44-pos-props-first-only":
        eff_checks = forbidden_checks[:1]
    elif mutant == "M45-pos-props-drop-last" and len(forbidden_checks) >= 2:
        eff_checks = forbidden_checks[:-1]

    def encode_state(st: str, fdict: dict[str, bool], cdict: dict[str, int]) -> tuple:
        return (st, tuple(fdict[f] for f in flag_order), tuple(cdict[c] for c in cnt_order))

    def decode_state(key: tuple) -> tuple[str, dict[str, bool], dict[str, int]]:
        st, fb, cv = key
        return st, dict(zip(flag_order, fb)), dict(zip(cnt_order, cv))

    def assumes_hold(fdict: dict[str, bool], cdict: dict[str, int]) -> bool:
        if mutant == "M09-assume-drop":
            return True
        return all(_check_guard(ag, fdict, cdict, counters, mutant) for ag in eff_assumes)

    def is_forbidden(st: str, depth: int, fdict: dict[str, bool], cdict: dict[str, int]) -> bool:
        for origin, kind, target, g in eff_checks:
            if mutant == "M11-prop-drop-forbid-state" and origin == "fs":
                continue
            if mutant == "M12-prop-drop-forbid-flag" and origin == "ff":
                continue
            if mutant == "M13-prop-drop-require-before" and origin in ("rb_state", "rb_flag"):
                continue
            if mutant == "M46-ctx-fs-skip-depth0" and origin == "fs" and depth == 0:
                continue
            if mutant == "M47-ctx-rb-state-skip-depth0" and origin == "rb_state" and depth == 0:
                continue
            if mutant == "M48-ctx-fs-skip-in-initial" and origin == "fs" and st == initial:
                continue
            if mutant == "M49-ctx-ff-skip-in-initial" and origin == "ff" and st == initial:
                continue
            if mutant == "M50-ctx-rb-state-skip-in-initial" and origin == "rb_state" and st == initial:
                continue
            if mutant == "M51-ctx-rb-flag-skip-in-initial" and origin == "rb_flag" and st == initial:
                continue
            if mutant == "M52-ctx-fs-skip-final-depth" and origin == "fs" and depth == eff_horizon:
                continue
            if mutant == "M53-ctx-ff-skip-final-depth" and origin == "ff" and depth == eff_horizon:
                continue
            if mutant == "M54-ctx-rb-state-skip-final-depth" and origin == "rb_state" and depth == eff_horizon:
                continue
            if mutant == "M55-ctx-rb-flag-skip-final-depth" and origin == "rb_flag" and depth == eff_horizon:
                continue

            eff_g = g
            if mutant == "M14-prop-drop-forbid-state-guard" and origin == "fs":
                eff_g = []
            elif mutant == "M15-prop-drop-forbid-flag-guard" and origin == "ff":
                eff_g = []
            elif mutant == "M16-prop-forbid-guard-first-atom" and origin in ("fs", "ff"):
                eff_g = g[:1]
            elif mutant == "M41-pos-prop-guard-drop-last" and origin in ("fs", "ff") and len(g) >= 2:
                eff_g = g[:-1]

            if kind == "state":
                if st == target and _check_guard(eff_g, fdict, cdict, counters, mutant):
                    return True
            else:
                if fdict[target] and _check_guard(eff_g, fdict, cdict, counters, mutant):
                    return True
        return False

    init_states_list = states if mutant == "M24-init-state-free" else [initial]
    base_flags = {f: False for f in flag_order}
    init_flag_variants = [base_flags]
    if mutant == "M25-init-flag-free":
        for f in flag_order:
            d_f = dict(base_flags)
            d_f[f] = True
            init_flag_variants.append(d_f)
    base_cnts = {c: 0 for c in cnt_order}
    init_cnt_variants = [base_cnts]
    if mutant == "M26-init-counter-free":
        for c in cnt_order:
            for val in (1, counters[c]):
                d_c = dict(base_cnts)
                d_c[c] = val
                init_cnt_variants.append(d_c)

    best_depth: dict[tuple, int] = {}
    # parent[key] = (predecessor key, transition name, role); initial states map to None.
    parent: dict[tuple, tuple[tuple, str, str] | None] = {}
    queue: collections.deque[tuple[tuple, int]] = collections.deque()
    for s0 in init_states_list:
        for f0 in init_flag_variants:
            for c0 in init_cnt_variants:
                if assumes_hold(f0, c0):
                    k0 = encode_state(s0, f0, c0)
                    if k0 not in best_depth:
                        best_depth[k0] = 0
                        parent[k0] = None
                        queue.append((k0, 0))

    if not queue:
        return {"status": "VACUOUS", "states_explored": 0}

    while queue:
        key, depth = queue.popleft()
        st, fdict, cdict = decode_state(key)
        if is_forbidden(st, depth, fdict, cdict):
            # Breadth-first order pops states in nondecreasing depth, so `depth` is the
            # shallowest step at which any reachable state violates a property.
            return {
                "status": "VIOLATION",
                "states_explored": len(best_depth),
                "violation_depth": depth,
                "witness": _witness_path(key, parent, flag_order, cnt_order),
            }
        if depth >= eff_horizon:
            continue

        for tname, src, dst, role, guard, sets, clears, incs, resets in parsed_trs:
            if mutant != "M07-deny-drop":
                if mutant == "M08-deny-ignore-role":
                    if tname in denied_names:
                        continue
                elif (role, tname) in denied:
                    continue
            if st != src:
                continue
            if mutant == "M56-ctx-tr-disable-self-loop" and src == dst:
                continue
            if mutant == "M57-ctx-tr-disable-from-initial" and src == initial:
                continue

            eff_tr_guard = guard
            if mutant == "M42-pos-tr-guard-first-only":
                eff_tr_guard = guard[:1]
            elif mutant == "M43-pos-tr-guard-drop-last" and len(guard) >= 2:
                eff_tr_guard = guard[:-1]
            if mutant != "M01-tr-drop-when" and not _check_guard(eff_tr_guard, fdict, cdict, counters, mutant):
                continue

            eff_incs = incs
            if mutant == "M33-pos-inc-first-only":
                eff_incs = incs[:1]
            elif mutant == "M34-pos-inc-drop-last" and len(incs) >= 2:
                eff_incs = incs[:-1]
            if mutant != "M06-tr-drop-inc-bound" and any(cdict[c] >= counters[c] for c in eff_incs):
                continue

            eff_sets = sets
            if mutant == "M29-pos-set-first-only":
                eff_sets = sets[:1]
            elif mutant == "M30-pos-set-drop-last" and len(sets) >= 2:
                eff_sets = sets[:-1]

            eff_clears = clears
            if mutant == "M31-pos-clear-first-only":
                eff_clears = clears[:1]
            elif mutant == "M32-pos-clear-drop-last" and len(clears) >= 2:
                eff_clears = clears[:-1]

            eff_resets = resets
            if mutant == "M35-pos-reset-first-only":
                eff_resets = resets[:1]
            elif mutant == "M36-pos-reset-drop-last" and len(resets) >= 2:
                eff_resets = resets[:-1]

            nf = dict(fdict)
            if mutant != "M02-tr-drop-set":
                for f in eff_sets:
                    nf[f] = True
            if mutant != "M03-tr-drop-clear":
                for f in eff_clears:
                    nf[f] = False
            nc = dict(cdict)
            if mutant != "M04-tr-drop-inc":
                for c in eff_incs:
                    nc[c] = min(counters[c], nc[c] + 1)
            if mutant != "M05-tr-drop-reset":
                for c in eff_resets:
                    nc[c] = 0

            succs = [(nf, nc)]
            if mutant == "M27-frame-flag-drop":
                touched_f = set(sets) | set(clears)
                for uf in flag_order:
                    if uf not in touched_f:
                        nf2 = dict(nf)
                        nf2[uf] = not nf2[uf]
                        succs.append((nf2, nc))
            elif mutant == "M28-frame-counter-drop":
                touched_c = set(incs) | set(resets)
                for uc in cnt_order:
                    if uc not in touched_c:
                        cmax = counters[uc]
                        cur_v = nc[uc]
                        for cand_v in ((cur_v + 1) % (cmax + 1), cmax if cur_v == 0 else 0):
                            nc2 = dict(nc)
                            nc2[uc] = cand_v
                            succs.append((nf, nc2))

            for sf, sc in succs:
                if mutant != "M10-assume-init-only" and not assumes_hold(sf, sc):
                    continue
                nkey = encode_state(dst, sf, sc)
                nd = depth + 1
                if nkey not in best_depth or nd < best_depth[nkey]:
                    best_depth[nkey] = nd
                    parent[nkey] = (key, tname, role)
                    queue.append((nkey, nd))

    return {"status": "VERIFIED", "states_explored": len(best_depth)}


# ---------------------------------------------------------------------------
# Symbolic 1-step semantics for per-instance translation validation (TV).
#
# Plain data only. Expressions:
#   True / False
#   ["cur", var, value]   current-state variable `var` has `value`
#   ["next", var, value]  next-state variable `var` has `value`
#   ["not", e]  ["and", e, ...]  ["or", e, ...]   (empty "and" is true, empty "or" is false)
# Variable, value and transition names follow the `.xry` correspondence fixed in spec.md
# ("Translation correspondence"); labels are the domain-level names used to print witnesses.
# ---------------------------------------------------------------------------


def _sx_cmp_values(cmax: int, op: str, rhs: int) -> list[int]:
    return [v for v in range(cmax + 1) if _eval_cmp(v, op, rhs)]


def _sx_guard(guard: list[tuple], counters: dict[str, int]) -> list:
    parts: list = ["and"]
    for item in guard:
        if item[0] == "flag":
            parts.append(["cur", "flg_" + item[1], item[2]])
        else:
            _, cname, op, rhs = item
            parts.append(["or", *[["cur", "cnt_" + cname, v] for v in _sx_cmp_values(counters[cname], op, rhs)]])
    return parts


def _sx_keep(var: str, values: list) -> list:
    """var' == var, spelled out over the finite domain."""
    return ["or", *[["and", ["cur", var, v], ["next", var, v]] for v in values]]


def semantics(text: str) -> dict:
    """Symbolic 1-step semantics of an `.aflow` program (bounded, horizon steps).

    Raises ValueError for every program `spec.md` declares invalid (same parser as `evaluate`).
    """
    prog = _parse_program(text)
    states = prog["states"]
    flags = prog["flags"]
    counters = prog["counters"]
    denied = set(prog["denies"])

    variables: list[dict] = [
        {
            "name": "wf_state",
            "kind": "enum",
            "values": ["st_" + s for s in states],
            "label": "state",
            "value_labels": list(states),
        }
    ]
    for f in flags:
        variables.append({"name": "flg_" + f, "kind": "bool", "label": f})
    for c, cmax in counters.items():
        variables.append({"name": "cnt_" + c, "kind": "int", "values": list(range(cmax + 1)), "label": c})

    init = ["and", ["cur", "wf_state", "st_" + prog["initial"]]]
    init += [["cur", "flg_" + f, False] for f in flags]
    init += [["cur", "cnt_" + c, 0] for c in counters]

    assume = ["and", *[_sx_guard(g, counters) for g in prog["assumes"]]]

    transitions: list[dict] = []
    for tname, src, dst, role, guard, sets, clears, incs, resets in prog["transitions"]:
        label = f"{tname} by {role}"
        if (role, tname) in denied:
            transitions.append({"name": "act_" + tname, "label": label, "rel": False})
            continue
        rel: list = [
            "and",
            ["cur", "wf_state", "st_" + src],
            _sx_guard(guard, counters),
            ["next", "wf_state", "st_" + dst],
        ]
        for f in flags:
            var = "flg_" + f
            if f in sets:
                rel.append(["next", var, True])
            elif f in clears:
                rel.append(["next", var, False])
            else:
                rel.append(_sx_keep(var, [True, False]))
        for c, cmax in counters.items():
            var = "cnt_" + c
            if c in incs:
                # c' = c + 1, enabled only while c < max (no disjunct for c == max).
                rel.append(["or", *[["and", ["cur", var, v], ["next", var, v + 1]] for v in range(cmax)]])
            elif c in resets:
                rel.append(["next", var, 0])
            else:
                rel.append(_sx_keep(var, list(range(cmax + 1))))
        transitions.append({"name": "act_" + tname, "label": label, "rel": rel})

    bad: list = ["or"]
    for _origin, kind, target, g in prog["checks"]:
        lhs = ["cur", "wf_state", "st_" + target] if kind == "state" else ["cur", "flg_" + target, True]
        bad.append(["and", lhs, _sx_guard(g, counters)])

    return {
        "mode": "bmc",
        "horizon": prog["horizon"],
        "vars": variables,
        "init": init,
        "assume": assume,
        "transitions": transitions,
        "bad": bad,
    }
