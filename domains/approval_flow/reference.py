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
import difflib

_CLAUSE_KEYWORDS_CLASSIC = frozenset({"when", "set", "clear", "inc", "reset"})
_CLAUSE_KEYWORDS = frozenset({"when", "set", "clear", "inc", "reset", "record", "clear_record"})
_CMP_OPS = frozenset({"==", "!=", "<", "<=", ">", ">="})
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


def _suggest(word: str, candidates) -> str:
    pool = sorted(set(candidates))
    if not pool:
        return ""
    matches = difflib.get_close_matches(word, pool, n=1, cutoff=0.6)
    return f" (did you mean {matches[0]!r}?)" if matches else ""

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
    # User, multi-role, record tracking, and separation of duties (U4)
    "M60-user-multi-role-first-only": "consider only the first declared role of each `user`",
    "M61-tr-by-roles-first-only": "consider only the first role in multi-role `transition ... by r1, r2`",
    "M62-tr-drop-record": "ignore transition `record` actor-tracking updates",
    "M63-tr-drop-clear-record": "ignore transition `clear_record` slot resets",
    "M64-pos-record-first-only": "apply only the first slot in multi-slot `record` clauses",
    "M65-guard-drop-actor-cmp": "treat `actor ==/!= <slot>` guards as always true",
    "M66-guard-drop-has-role": "treat `<slot> has_role` / `!<slot> has_role` guards as always true",
    "M67-guard-drop-slot-cmp": "treat `<slot> ==/!= ...` record comparisons as always true",
    "M68-prop-drop-separate": "ignore `separate <s1> <s2>` separation-of-duties properties",
    "M69-deny-user-drop": "ignore `deny <user> <transition>` user-specific RBAC blocks",
    "M70-deny-role-no-override": "allow multi-role users when another listed role is allowed even if one held role is denied",
    "M71-frame-record-drop": "allow unmodified `records` slots to change value across transitions",
    "M72-init-record-free": "allow `records` slots to start populated at step 0 instead of `none`",
    # Fine-grained semantic & position/index mutants (R3)
    "M73-user-multi-role-drop-last": "drop the last declared role of each multi-role `user`",
    "M74-tr-by-roles-drop-last": "drop the last role in multi-role `transition ... by r1, r2`",
    "M75-pos-record-drop-last": "drop the last slot in multi-slot `record` clauses",
    "M76-pos-clear-record-first-only": "apply only the first slot in multi-slot `clear_record` clauses",
    "M77-pos-clear-record-drop-last": "drop the last slot in multi-slot `clear_record` clauses",
    "M78-actor-eq-flip": "evaluate `actor == <slot>` as `!=`",
    "M79-actor-ne-flip": "evaluate `actor != <slot>` as `==`",
    "M80-actor-cmp-flip-on-none": "invert `actor ==/!= <slot>` when `<slot> == none`",
    "M81-slot-eq-user-flip": "evaluate `<slot> == <user>` as `!=`",
    "M82-slot-ne-user-flip": "evaluate `<slot> != <user>` as `==`",
    "M83-slot-cmp-user-flip-on-none": "invert `<slot> ==/!= <user>` when `<slot> == none`",
    "M84-slot-cmp-none-flip": "invert `<slot> == none` and `<slot> != none` comparisons",
    "M85-slot-cmp-slot-flip": "invert `<slot1> == <slot2>` and `<slot1> != <slot2>` comparisons",
    "M86-slot-cmp-slot-flip-both-none": "invert `<slot1> ==/!= <slot2>` when both slots are `none`",
    "M87-has-role-pos-flip": "invert positive `<slot> has_role <role>` guards",
    "M88-has-role-neg-flip": "invert negative `!<slot> has_role <role>` guards",
    "M89-has-role-flip-on-none": "invert `<slot> has_role` / `!<slot> has_role` when `<slot> == none`",
    "M90-has-role-first-match-only": "consider only the first matching user in `<slot> has_role <role>`",
    "M91-separate-forbid-both-none": "treat both slots equal to `none` as violating `separate <s1> <s2>`",
    "M92-separate-first-user-only": "check `separate <s1> <s2>` only for the first declared user",
    "M93-user-disable-index4": "disable transitions performed by the 5th declared user (index 4)",
    "M94-user-disable-index5": "disable transitions performed by the 6th declared user (index 5)",
    "M95-record-drop-slot3": "ignore `record` updates to the 4th declared record slot (index 3)",
    "M96-clear-record-drop-slot3": "ignore `clear_record` updates to the 4th declared record slot (index 3)",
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
    cur: _TokenCursor,
    flags: set[str],
    counters: dict[str, int],
    stop_at_clauses: bool = False,
    *,
    users: set[str] | None = None,
    roles: set[str] | None = None,
    records: set[str] | None = None,
    allow_actor: bool = False,
    clause_kws: frozenset[str] = _CLAUSE_KEYWORDS_CLASSIC,
) -> list[tuple]:
    u_set = users or set()
    r_set = roles or set()
    rec_set = records or set()
    atoms: list[tuple] = []
    var_pool = flags | set(counters) | rec_set
    while True:
        tok = cur.peek()
        if tok is None:
            raise ValueError(f"line {cur.line_no}: expected guard atom")
        if tok[0] == "BANG":
            cur.next()
            name = cur.expect_ident("flag or record slot")
            if cur.peek() == ("IDENT", "has_role"):
                cur.next()
                role = cur.expect_ident("role")
                if not u_set:
                    raise ValueError(f"line {cur.line_no}: `has_role` requires a `user` declaration")
                if name not in rec_set:
                    raise ValueError(f"line {cur.line_no}: undeclared record slot {name!r}" + _suggest(name, rec_set))
                if role not in r_set:
                    raise ValueError(f"line {cur.line_no}: undeclared role {role!r}" + _suggest(role, r_set))
                atoms.append(("has_role", name, role, False))
            else:
                if name not in flags:
                    raise ValueError(f"line {cur.line_no}: undeclared flag {name!r}" + _suggest(name, flags))
                atoms.append(("flag", name, False))
        elif tok[0] == "IDENT":
            name = cur.expect_ident("flag, counter, or record")
            nxt = cur.peek()
            if nxt == ("IDENT", "has_role"):
                cur.next()
                role = cur.expect_ident("role")
                if not u_set:
                    raise ValueError(f"line {cur.line_no}: `has_role` requires a `user` declaration")
                if name not in rec_set:
                    raise ValueError(f"line {cur.line_no}: undeclared record slot {name!r}" + _suggest(name, rec_set))
                if role not in r_set:
                    raise ValueError(f"line {cur.line_no}: undeclared role {role!r}" + _suggest(role, r_set))
                atoms.append(("has_role", name, role, True))
            elif nxt is not None and nxt[0] == "OP":
                op = str(cur.next()[1])
                if name == "actor" and u_set:
                    if not allow_actor:
                        raise ValueError(f"line {cur.line_no}: `actor` comparison allowed only in transition `when`")
                    if op not in ("==", "!="):
                        raise ValueError(f"line {cur.line_no}: invalid `actor` comparison op {op!r}")
                    slot = cur.expect_ident("record slot")
                    if slot not in rec_set:
                        raise ValueError(f"line {cur.line_no}: undeclared record slot {slot!r}" + _suggest(slot, rec_set))
                    atoms.append(("actor_cmp", slot, op))
                elif name in rec_set:
                    if not u_set:
                        raise ValueError(f"line {cur.line_no}: record comparison requires a `user` declaration")
                    if op not in ("==", "!="):
                        raise ValueError(f"line {cur.line_no}: invalid record comparison op {op!r}")
                    rhs = cur.expect_ident("none, user, or record slot")
                    if rhs != "none" and rhs not in u_set and rhs not in rec_set:
                        raise ValueError(
                            f"line {cur.line_no}: unknown record target {rhs!r}" + _suggest(rhs, u_set | rec_set | {"none"})
                        )
                    atoms.append(("slot_cmp", name, op, rhs))
                else:
                    if op not in _CMP_OPS:
                        raise ValueError(f"line {cur.line_no}: invalid comparison op {op!r}")
                    rhs = cur.expect_int("counter comparison bound")
                    if name not in counters:
                        raise ValueError(f"line {cur.line_no}: undeclared counter {name!r}" + _suggest(name, counters))
                    cmax = counters[name]
                    if rhs < 0 or rhs > cmax:
                        raise ValueError(f"line {cur.line_no}: value {rhs} outside 0..{cmax}")
                    atoms.append(("cmp", name, op, rhs))
            else:
                if name not in flags:
                    raise ValueError(f"line {cur.line_no}: undeclared flag {name!r}" + _suggest(name, var_pool))
                atoms.append(("flag", name, True))
        else:
            raise ValueError(f"line {cur.line_no}: invalid guard token {tok!r}")

        nxt = cur.peek()
        if nxt == ("IDENT", "and"):
            cur.next()
            continue
        if stop_at_clauses and nxt is not None and nxt[0] == "IDENT" and nxt[1] in clause_kws:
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
    *,
    rec_vals: dict[str, str] | None = None,
    actor: str | None = None,
    user_roles: dict[str, tuple[str, ...]] | None = None,
) -> bool:
    for item in guard:
        kind = item[0]
        if kind == "flag":
            if flag_vals[item[1]] != item[2]:
                return False
        elif kind == "actor_cmp":
            if mutant == "M65-guard-drop-actor-cmp":
                continue
            assert rec_vals is not None and actor is not None
            _, slot, op = item
            cur_u = rec_vals[slot]
            eff_op = op
            if mutant == "M78-actor-eq-flip" and op == "==":
                eff_op = "!="
            elif mutant == "M79-actor-ne-flip" and op == "!=":
                eff_op = "=="
            ok = (cur_u == actor) if eff_op == "==" else (cur_u != actor)
            if mutant == "M80-actor-cmp-flip-on-none" and cur_u == "none":
                ok = not ok
            if not ok:
                return False
        elif kind == "has_role":
            if mutant == "M66-guard-drop-has-role":
                continue
            assert rec_vals is not None and user_roles is not None
            _, slot, role, want = item
            cur_u = rec_vals[slot]
            has = False
            if cur_u != "none":
                if mutant == "M90-has-role-first-match-only":
                    first_u = next((u for u, rs in user_roles.items() if role in rs), None)
                    has = cur_u == first_u
                else:
                    eff_roles = user_roles[cur_u]
                    if mutant == "M60-user-multi-role-first-only":
                        eff_roles = eff_roles[:1]
                    elif mutant == "M73-user-multi-role-drop-last" and len(eff_roles) >= 2:
                        eff_roles = eff_roles[:-1]
                    has = role in eff_roles
            if mutant == "M89-has-role-flip-on-none" and cur_u == "none":
                has = not has
            ok = has == want
            if mutant == "M87-has-role-pos-flip" and want:
                ok = not ok
            elif mutant == "M88-has-role-neg-flip" and not want:
                ok = not ok
            if not ok:
                return False
        elif kind == "slot_cmp":
            if mutant == "M67-guard-drop-slot-cmp":
                continue
            assert rec_vals is not None
            _, slot, op, rhs = item
            v_l = rec_vals[slot]
            is_slot_rhs = rhs in rec_vals
            is_user_rhs = rhs != "none" and not is_slot_rhs
            v_r = rec_vals[rhs] if is_slot_rhs else rhs
            eff_op = op
            if is_user_rhs:
                if mutant == "M81-slot-eq-user-flip" and op == "==":
                    eff_op = "!="
                elif mutant == "M82-slot-ne-user-flip" and op == "!=":
                    eff_op = "=="
            ok = (v_l == v_r) if eff_op == "==" else (v_l != v_r)
            if mutant == "M83-slot-cmp-user-flip-on-none" and is_user_rhs and v_l == "none":
                ok = not ok
            elif mutant == "M84-slot-cmp-none-flip" and rhs == "none":
                ok = not ok
            elif mutant == "M85-slot-cmp-slot-flip" and is_slot_rhs:
                ok = not ok
            elif mutant == "M86-slot-cmp-slot-flip-both-none" and is_slot_rhs and v_l == "none" and v_r == "none":
                ok = not ok
            if not ok:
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
    rec_order: tuple[str, ...] = (),
    user_roles: dict[str, tuple[str, ...]] | None = None,
) -> list[dict]:
    """Rebuild the BFS path to `key` as domain-level steps (state, true flags, counters, records)."""
    chain: list[tuple[tuple, str | None, str | None, str | None]] = []
    cur: tuple | None = key
    while cur is not None:
        link = parent[cur]
        if link is None:
            chain.append((cur, None, None, None))
            break
        if len(link) == 3:
            prev, tname, role = link
            uname = None
        else:
            prev, tname, role, uname = link
        chain.append((cur, tname, role, uname))
        cur = prev
    chain.reverse()
    steps: list[dict] = []
    for i, (k, tname, role, uname) in enumerate(chain):
        st, fb, cv = k[0], k[1], k[2]
        rv = k[3] if len(k) > 3 else ()
        step: dict = {"step": i}
        if tname is not None:
            step["transition"] = tname
            if uname is not None:
                step["user"] = uname
                if user_roles and uname in user_roles:
                    step["role"] = ",".join(user_roles[uname])
            elif role is not None:
                step["role"] = role
        step["state"] = st
        step["flags"] = [f for f, v in zip(flag_order, fb) if v]
        step["counters"] = dict(zip(cnt_order, cv))
        if rec_order:
            step["records"] = dict(zip(rec_order, rv))
        steps.append(step)
    return steps


def _parse_program(text: str) -> dict:
    """Parse `.aflow` text (character-level lexer + recursive descent, from `spec.md`).

    Shared by `evaluate` (explicit-state BFS) and `semantics` (symbolic 1-step semantics).
    Raises ValueError for every program `spec.md` declares invalid.
    """
    text = text.replace("\r\n", "\n")
    if "\r" in text:
        raise ValueError("approval_flow: bare CR characters are not supported")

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

    raw_assumes: list[_TokenCursor] = []
    raw_denies: list[tuple[int, str, str]] = []
    raw_transitions: list[_TokenCursor] = []
    raw_fs: list[_TokenCursor] = []
    raw_ff: list[_TokenCursor] = []
    raw_rb: list[tuple[int, str, str, str]] = []
    raw_separates: list[_TokenCursor] = []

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
        elif kw == "user":
            uname = cur.expect_ident("user")
            if "__" in uname:
                raise ValueError(f"line {line_no}: user name {uname!r} cannot contain '__'")
            if uname in ("none", "actor", "record", "clear_record"):
                raise ValueError(f"line {line_no}: reserved name {uname!r} cannot be a user")
            if uname in user_roles:
                raise ValueError(f"line {line_no}: duplicate user {uname!r}")
            cur.expect_kind("COLON")
            uroles = cur.parse_csv_idents("user role")
            cur.expect_eol()
            if len(uroles) > 8:
                raise ValueError(f"line {line_no}: user {uname!r} exceeds maximum 8 roles")
            if len(users) >= MAX_USERS:
                raise ValueError(f"line {line_no}: users count exceeds maximum {MAX_USERS}")
            users.append(uname)
            user_roles[uname] = tuple(uroles)
            raw_users.append((line_no, uname, uroles))
        elif kw == "records":
            if records_seen:
                raise ValueError(f"line {line_no}: duplicate records")
            records = cur.parse_csv_idents("record")
            cur.expect_eol()
            if len(records) > MAX_RECORDS:
                raise ValueError(f"line {line_no}: records count exceeds maximum {MAX_RECORDS}")
            for rname in records:
                if rname in ("none", "actor", "record", "clear_record"):
                    raise ValueError(f"line {line_no}: reserved name {rname!r} cannot be a record slot")
            records_line = line_no
            records_seen = True
        elif kw == "flags":
            if flags_seen:
                raise ValueError(f"line {line_no}: duplicate flags")
            flags = cur.parse_csv_idents("flag")
            cur.expect_eol()
            if len(flags) > 16:
                raise ValueError(f"line {line_no}: flags count {len(flags)} > 16")
            flags_line = line_no
            flags_seen = True
        elif kw == "counter":
            cname = cur.expect_ident("counter name")
            cmax = cur.expect_int("counter max")
            cur.expect_eol()
            if not (1 <= cmax <= 10) or cname in counters:
                raise ValueError(f"line {line_no}: invalid counter {cname!r} max={cmax}")
            counters[cname] = cmax
            counter_lines[cname] = line_no
        elif kw == "assume":
            if not cur.has_more():
                raise ValueError(f"line {line_no}: empty assume")
            raw_assumes.append(cur)
        elif kw == "deny":
            role = cur.expect_ident("role or user")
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
        elif kw == "separate":
            raw_separates.append(cur)
        else:
            raise ValueError(f"line {line_no}: unrecognized directive {kw!r}" + _suggest(kw, _DIRECTIVE_KEYWORDS))

    if states is None or initial is None or roles is None:
        raise ValueError("missing required states/initial/roles declaration")
    if initial not in states:
        raise ValueError(f"initial state {initial!r} undeclared" + _suggest(initial, states))
    flag_set = set(flags)
    if flag_set & set(counters):
        raise ValueError("flag/counter name collision")
    state_set = set(states)
    role_set = set(roles)
    user_set = set(users)
    rec_set = set(records)

    if users:
        for fn in flags:
            if fn in ("none", "actor", "record", "clear_record"):
                raise ValueError(f"line {flags_line}: reserved name {fn!r} cannot be a flag when `user` is declared")
        for cn, cln in counter_lines.items():
            if cn in ("none", "actor", "record", "clear_record"):
                raise ValueError(f"line {cln}: reserved name {cn!r} cannot be a counter when `user` is declared")
    if records and not users:
        raise ValueError(f"line {records_line}: `records` requires at least one `user` declaration")
    for ln, uname, uroles in raw_users:
        for r in uroles:
            if r not in role_set:
                raise ValueError(f"line {ln}: undeclared role {r!r} for user {uname!r}" + _suggest(r, role_set))
    for ln, uname, _ur in raw_users:
        if uname in (state_set | role_set | flag_set | set(counters) | rec_set):
            raise ValueError(f"line {ln}: user {uname!r} collides with another declaration")
    for s in records:
        if s in (user_set | role_set | flag_set | set(counters)):
            raise ValueError(f"line {records_line}: record slot {s!r} collides with another declaration")

    assumes: list[list[tuple]] = []
    for cur in raw_assumes:
        g = _parse_guard_tokens(cur, flag_set, counters, users=user_set, roles=role_set, records=rec_set)
        cur.expect_eol()
        assumes.append(g)

    if users and len(raw_transitions) > MAX_TRANSITIONS:
        raise ValueError(f"transitions count exceeds maximum {MAX_TRANSITIONS}")

    parsed_trs = []
    tr_names: set[str] = set()
    expanded_actions = 0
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
        tr_roles = cur.parse_csv_idents("role")
        if tname in tr_names:
            raise ValueError(f"line {ln}: duplicate transition {tname!r}")
        if users and "__" in tname:
            raise ValueError(f"line {ln}: transition name {tname!r} cannot contain '__' when users are declared")
        if src not in state_set:
            raise ValueError(f"line {ln}: undeclared source state {src!r}" + _suggest(src, state_set))
        if dst not in state_set:
            raise ValueError(f"line {ln}: undeclared target state {dst!r}" + _suggest(dst, state_set))
        if len(tr_roles) > 1 and not users:
            raise ValueError(f"line {ln}: multiple roles in `by` require at least one `user` declaration")
        for r_chk in tr_roles:
            if r_chk not in role_set:
                raise ValueError(f"line {ln}: undeclared role {r_chk!r}" + _suggest(r_chk, role_set))
        tr_names.add(tname)

        seen_clauses: set[str] = set()
        guard: list[tuple] = []
        sets: list[str] = []
        clears: list[str] = []
        incs: list[str] = []
        resets: list[str] = []
        tr_records: list[str] = []
        tr_clear_records: list[str] = []

        clause_kws = _CLAUSE_KEYWORDS if users else _CLAUSE_KEYWORDS_CLASSIC
        while cur.has_more():
            ckw = cur.expect_ident("transition clause keyword")
            if ckw not in clause_kws:
                raise ValueError(f"line {ln}: unknown transition clause {ckw!r}")
            if ckw in seen_clauses:
                raise ValueError(f"line {ln}: duplicate transition clause {ckw!r}")
            seen_clauses.add(ckw)
            if ckw == "when":
                guard = _parse_guard_tokens(
                    cur,
                    flag_set,
                    counters,
                    stop_at_clauses=True,
                    users=user_set,
                    roles=role_set,
                    records=rec_set,
                    allow_actor=True,
                    clause_kws=clause_kws,
                )
            elif ckw == "set":
                sets = cur.parse_csv_idents("flag")
            elif ckw == "clear":
                clears = cur.parse_csv_idents("flag")
            elif ckw == "inc":
                incs = cur.parse_csv_idents("counter")
            elif ckw == "reset":
                resets = cur.parse_csv_idents("counter")
            elif ckw == "record":
                tr_records = cur.parse_csv_idents("record")
            elif ckw == "clear_record":
                tr_clear_records = cur.parse_csv_idents("record")

        if (tr_records or tr_clear_records) and not users:
            raise ValueError(f"line {ln}: `record` / `clear_record` requires a `user` declaration")
        for f in sets + clears:
            if f not in flag_set:
                raise ValueError(f"line {ln}: invalid flag {f!r}" + _suggest(f, flag_set))
        if set(sets) & set(clears):
            raise ValueError(f"line {ln}: invalid set/clear flags in {tname!r}")
        for c in incs + resets:
            if c not in counters:
                raise ValueError(f"line {ln}: invalid counter {c!r}" + _suggest(c, counters))
        if set(incs) & set(resets):
            raise ValueError(f"line {ln}: invalid inc/reset counters in {tname!r}")
        for s in tr_records + tr_clear_records:
            if s not in rec_set:
                raise ValueError(f"line {ln}: undeclared record slot {s!r}" + _suggest(s, rec_set))
        if set(tr_records) & set(tr_clear_records):
            raise ValueError(f"line {ln}: record slot cannot be both record and clear_record in {tname!r}")

        if users:
            elig = [u for u in users if set(user_roles[u]) & set(tr_roles)]
            expanded_actions += len(elig) if elig else 1
            if expanded_actions > MAX_EXPANDED_ACTIONS:
                raise ValueError(f"line {ln}: expanded user-mode actions exceed maximum {MAX_EXPANDED_ACTIONS}")

        parsed_trs.append((tname, src, dst, tuple(tr_roles), guard, sets, clears, incs, resets, tr_records, tr_clear_records))

    denied_list: list[tuple[str, str]] = []
    for ln, role_or_user, tname in raw_denies:
        if role_or_user not in role_set and role_or_user not in user_set:
            raise ValueError(f"line {ln}: unknown role/user {role_or_user!r}" + _suggest(role_or_user, role_set | user_set))
        if tname not in tr_names:
            raise ValueError(f"line {ln}: unknown transition {tname!r} in deny" + _suggest(tname, tr_names))
        denied_list.append((role_or_user, tname))

    forbidden_checks: list[tuple[str, str, object, list[tuple]]] = []
    for cur in raw_fs:
        st = cur.expect_ident("forbid_state target")
        if st not in state_set:
            raise ValueError(f"line {cur.line_no}: unknown forbid_state {st!r}" + _suggest(st, state_set))
        g: list[tuple] = []
        if cur.has_more():
            wkw = cur.expect_ident("'when'")
            if wkw != "when":
                raise ValueError(f"line {cur.line_no}: expected 'when', got {wkw!r}")
            g = _parse_guard_tokens(cur, flag_set, counters, users=user_set, roles=role_set, records=rec_set)
        cur.expect_eol()
        forbidden_checks.append(("fs", "state", st, g))

    for cur in raw_ff:
        fl = cur.expect_ident("forbid_flag target")
        if fl not in flag_set:
            raise ValueError(f"line {cur.line_no}: unknown forbid_flag {fl!r}" + _suggest(fl, flag_set))
        g = []
        if cur.has_more():
            wkw = cur.expect_ident("'when'")
            if wkw != "when":
                raise ValueError(f"line {cur.line_no}: expected 'when', got {wkw!r}")
            g = _parse_guard_tokens(cur, flag_set, counters, users=user_set, roles=role_set, records=rec_set)
        cur.expect_eol()
        forbidden_checks.append(("ff", "flag", fl, g))

    for ln, kind, target, req in raw_rb:
        if req not in flag_set:
            raise ValueError(f"line {ln}: unknown require_before flag {req!r}" + _suggest(req, flag_set))
        if kind == "state":
            if target not in state_set:
                raise ValueError(f"line {ln}: unknown require_before state {target!r}" + _suggest(target, state_set))
            forbidden_checks.append(("rb_state", "state", target, [("flag", req, False)]))
        elif kind == "flag":
            if target not in flag_set:
                raise ValueError(f"line {ln}: unknown require_before flag {target!r}" + _suggest(target, flag_set))
            forbidden_checks.append(("rb_flag", "flag", target, [("flag", req, False)]))
        else:
            raise ValueError(f"line {ln}: unknown require_before kind {kind!r}")

    for cur in raw_separates:
        if not users:
            raise ValueError(f"line {cur.line_no}: `separate` requires at least one `user` declaration")
        s1 = cur.expect_ident("record slot")
        s2 = cur.expect_ident("record slot")
        cur.expect_eol()
        if s1 not in rec_set:
            raise ValueError(f"line {cur.line_no}: unknown record slot {s1!r}" + _suggest(s1, rec_set))
        if s2 not in rec_set:
            raise ValueError(f"line {cur.line_no}: unknown record slot {s2!r}" + _suggest(s2, rec_set))
        if s1 == s2:
            raise ValueError(f"line {cur.line_no}: `separate` slots must be distinct")
        forbidden_checks.append(("sep", "separate", (s1, s2), []))

    if not forbidden_checks:
        raise ValueError("no safety property declared")

    return {
        "horizon": horizon,
        "states": states,
        "initial": initial,
        "roles": roles,
        "users": users,
        "user_roles": user_roles,
        "records": records,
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
    users = prog["users"]
    user_roles = prog["user_roles"]
    records = prog["records"]
    flags = prog["flags"]
    counters = prog["counters"]
    assumes = prog["assumes"]
    parsed_trs = prog["transitions"]
    denied_list = prog["denies"]
    forbidden_checks = prog["checks"]

    flag_order = tuple(flags)
    cnt_order = tuple(counters.keys())
    rec_order = tuple(records)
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

    def encode_state(st: str, fdict: dict[str, bool], cdict: dict[str, int], rdict: dict[str, str]) -> tuple:
        return (
            st,
            tuple(fdict[f] for f in flag_order),
            tuple(cdict[c] for c in cnt_order),
            tuple(rdict[s] for s in rec_order),
        )

    def decode_state(key: tuple) -> tuple[str, dict[str, bool], dict[str, int], dict[str, str]]:
        st, fb, cv, rv = key
        return st, dict(zip(flag_order, fb)), dict(zip(cnt_order, cv)), dict(zip(rec_order, rv))

    def assumes_hold(fdict: dict[str, bool], cdict: dict[str, int], rdict: dict[str, str]) -> bool:
        if mutant == "M09-assume-drop":
            return True
        return all(
            _check_guard(ag, fdict, cdict, counters, mutant, rec_vals=rdict, user_roles=user_roles)
            for ag in eff_assumes
        )

    def is_forbidden(
        st: str, depth: int, fdict: dict[str, bool], cdict: dict[str, int], rdict: dict[str, str]
    ) -> bool:
        for origin, kind, target, g in eff_checks:
            if mutant == "M11-prop-drop-forbid-state" and origin == "fs":
                continue
            if mutant == "M12-prop-drop-forbid-flag" and origin == "ff":
                continue
            if mutant == "M13-prop-drop-require-before" and origin in ("rb_state", "rb_flag"):
                continue
            if mutant == "M68-prop-drop-separate" and origin == "sep":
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

            if kind == "separate":
                s1, s2 = target  # type: ignore[misc]
                if mutant == "M91-separate-forbid-both-none":
                    if rdict[s1] == rdict[s2]:
                        return True
                elif mutant == "M92-separate-first-user-only":
                    if users and rdict[s1] == users[0] and rdict[s2] == users[0]:
                        return True
                elif rdict[s1] != "none" and rdict[s1] == rdict[s2]:
                    return True
            elif kind == "state":
                if st == target and _check_guard(
                    eff_g, fdict, cdict, counters, mutant, rec_vals=rdict, user_roles=user_roles
                ):
                    return True
            else:
                if fdict[target] and _check_guard(
                    eff_g, fdict, cdict, counters, mutant, rec_vals=rdict, user_roles=user_roles
                ):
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
    base_recs = {s: "none" for s in rec_order}
    init_rec_variants = [base_recs]
    if mutant == "M72-init-record-free" and users:
        for s in rec_order:
            for u in (users[0], users[-1]):
                d_r = dict(base_recs)
                d_r[s] = u
                init_rec_variants.append(d_r)

    best_depth: dict[tuple, int] = {}
    parent: dict[tuple, tuple | None] = {}
    queue: collections.deque[tuple[tuple, int]] = collections.deque()
    for s0 in init_states_list:
        for f0 in init_flag_variants:
            for c0 in init_cnt_variants:
                for r0 in init_rec_variants:
                    if assumes_hold(f0, c0, r0):
                        k0 = encode_state(s0, f0, c0, r0)
                        if k0 not in best_depth:
                            best_depth[k0] = 0
                            parent[k0] = None
                            queue.append((k0, 0))

    if not queue:
        return {"status": "VACUOUS", "states_explored": 0}

    while queue:
        key, depth = queue.popleft()
        st, fdict, cdict, rdict = decode_state(key)
        if is_forbidden(st, depth, fdict, cdict, rdict):
            return {
                "status": "VIOLATION",
                "states_explored": len(best_depth),
                "violation_depth": depth,
                "witness": _witness_path(key, parent, flag_order, cnt_order, rec_order, user_roles),
            }
        if depth >= eff_horizon:
            continue

        for tname, src, dst, tr_roles, guard, sets, clears, incs, resets, tr_recs, tr_clr_recs in parsed_trs:
            if st != src:
                continue
            if mutant == "M56-ctx-tr-disable-self-loop" and src == dst:
                continue
            if mutant == "M57-ctx-tr-disable-from-initial" and src == initial:
                continue

            eff_tr_roles = tr_roles
            if mutant == "M61-tr-by-roles-first-only":
                eff_tr_roles = tr_roles[:1]
            elif mutant == "M74-tr-by-roles-drop-last" and len(tr_roles) >= 2:
                eff_tr_roles = tr_roles[:-1]
            if users:
                actor_candidates: list[tuple[str | None, str | None]] = []
                for idx_u, uname in enumerate(users):
                    if mutant == "M93-user-disable-index4" and idx_u == 4:
                        continue
                    if mutant == "M94-user-disable-index5" and idx_u == 5:
                        continue
                    u_r = user_roles[uname]
                    if mutant == "M60-user-multi-role-first-only":
                        u_r = u_r[:1]
                    elif mutant == "M73-user-multi-role-drop-last" and len(u_r) >= 2:
                        u_r = u_r[:-1]
                    if not (set(u_r) & set(eff_tr_roles)):
                        continue
                    if mutant != "M07-deny-drop":
                        if mutant == "M08-deny-ignore-role":
                            if tname in denied_names:
                                continue
                        else:
                            if mutant != "M69-deny-user-drop" and (uname, tname) in denied:
                                continue
                            if mutant == "M70-deny-role-no-override":
                                if all((r, tname) in denied for r in u_r if r in eff_tr_roles):
                                    continue
                            elif any((r, tname) in denied for r in u_r):
                                continue
                    actor_candidates.append((tr_roles[0], uname))
            else:
                role = tr_roles[0]
                if mutant != "M07-deny-drop":
                    if mutant == "M08-deny-ignore-role":
                        if tname in denied_names:
                            continue
                    elif (role, tname) in denied:
                        continue
                actor_candidates = [(role, None)]

            for link_role, actor_u in actor_candidates:
                eff_tr_guard = guard
                if mutant == "M42-pos-tr-guard-first-only":
                    eff_tr_guard = guard[:1]
                elif mutant == "M43-pos-tr-guard-drop-last" and len(guard) >= 2:
                    eff_tr_guard = guard[:-1]
                if mutant != "M01-tr-drop-when" and not _check_guard(
                    eff_tr_guard,
                    fdict,
                    cdict,
                    counters,
                    mutant,
                    rec_vals=rdict,
                    actor=actor_u,
                    user_roles=user_roles,
                ):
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

                eff_recs = tr_recs
                if mutant == "M64-pos-record-first-only":
                    eff_recs = tr_recs[:1]
                elif mutant == "M75-pos-record-drop-last" and len(tr_recs) >= 2:
                    eff_recs = tr_recs[:-1]
                elif mutant == "M95-record-drop-slot3" and len(rec_order) > 3:
                    eff_recs = [s for s in eff_recs if s != rec_order[3]]

                eff_clr_recs = tr_clr_recs
                if mutant == "M76-pos-clear-record-first-only":
                    eff_clr_recs = tr_clr_recs[:1]
                elif mutant == "M77-pos-clear-record-drop-last" and len(tr_clr_recs) >= 2:
                    eff_clr_recs = tr_clr_recs[:-1]
                elif mutant == "M96-clear-record-drop-slot3" and len(rec_order) > 3:
                    eff_clr_recs = [s for s in eff_clr_recs if s != rec_order[3]]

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
                nr = dict(rdict)
                if actor_u is not None and mutant != "M62-tr-drop-record":
                    for s in eff_recs:
                        nr[s] = actor_u
                if mutant != "M63-tr-drop-clear-record":
                    for s in eff_clr_recs:
                        nr[s] = "none"

                succs = [(nf, nc, nr)]
                if mutant == "M27-frame-flag-drop":
                    touched_f = set(sets) | set(clears)
                    for uf in flag_order:
                        if uf not in touched_f:
                            nf2 = dict(nf)
                            nf2[uf] = not nf2[uf]
                            succs.append((nf2, nc, nr))
                elif mutant == "M28-frame-counter-drop":
                    touched_c = set(incs) | set(resets)
                    for uc in cnt_order:
                        if uc not in touched_c:
                            cmax = counters[uc]
                            cur_v = nc[uc]
                            for cand_v in ((cur_v + 1) % (cmax + 1), cmax if cur_v == 0 else 0):
                                nc2 = dict(nc)
                                nc2[uc] = cand_v
                                succs.append((nf, nc2, nr))
                elif mutant == "M71-frame-record-drop" and users:
                    touched_r = set(tr_recs) | set(tr_clr_recs)
                    for us in rec_order:
                        if us not in touched_r:
                            nr2 = dict(nr)
                            nr2[us] = users[0] if nr2[us] == "none" else "none"
                            succs.append((nf, nc, nr2))

                for sf, sc, sr in succs:
                    if mutant != "M10-assume-init-only" and not assumes_hold(sf, sc, sr):
                        continue
                    nkey = encode_state(dst, sf, sc, sr)
                    nd = depth + 1
                    if nkey not in best_depth or nd < best_depth[nkey]:
                        best_depth[nkey] = nd
                        parent[nkey] = (key, tname, link_role, actor_u)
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


def _sx_guard(
    guard: list[tuple],
    counters: dict[str, int],
    users: list[str] = (),  # type: ignore[assignment]
    user_roles: dict[str, tuple[str, ...]] | None = None,
    actor: str | None = None,
) -> list:
    parts: list = ["and"]
    u_roles = user_roles or {}
    for item in guard:
        kind = item[0]
        if kind == "flag":
            parts.append(["cur", "flg_" + item[1], item[2]])
        elif kind == "actor_cmp":
            assert actor is not None
            _, slot, op = item
            eq = ["cur", "rec_" + slot, "u_" + actor]
            parts.append(eq if op == "==" else ["not", eq])
        elif kind == "slot_cmp":
            _, slot, op, rhs = item
            if rhs == "none" or rhs in u_roles:
                eq = ["cur", "rec_" + slot, "u_" + rhs]
                parts.append(eq if op == "==" else ["not", eq])
            else:
                vals = ["none", *users]
                eq = [
                    "or",
                    *[["and", ["cur", "rec_" + slot, "u_" + v], ["cur", "rec_" + rhs, "u_" + v]] for v in vals],
                ]
                parts.append(eq if op == "==" else ["not", eq])
        elif kind == "has_role":
            _, slot, role, want = item
            matching = [u for u in users if role in u_roles[u]]
            if want:
                if not matching:
                    parts.append(False)
                else:
                    parts.append(["or", *[["cur", "rec_" + slot, "u_" + u] for u in matching]])
            else:
                if not matching:
                    parts.append(True)
                else:
                    parts.append(["and", *[["not", ["cur", "rec_" + slot, "u_" + u]] for u in matching]])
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
    users = prog["users"]
    user_roles = prog["user_roles"]
    records = prog["records"]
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
    rec_xry_vals = ["u_none", *("u_" + u for u in users)]
    rec_labels = ["none", *users]
    for s in records:
        variables.append(
            {
                "name": "rec_" + s,
                "kind": "enum",
                "values": list(rec_xry_vals),
                "label": s,
                "value_labels": list(rec_labels),
            }
        )

    init: list = ["and", ["cur", "wf_state", "st_" + prog["initial"]]]
    init += [["cur", "flg_" + f, False] for f in flags]
    init += [["cur", "cnt_" + c, 0] for c in counters]
    init += [["cur", "rec_" + s, "u_none"] for s in records]

    assume = ["and", *[_sx_guard(g, counters, users, user_roles) for g in prog["assumes"]]]

    def _build_rel(
        src: str,
        dst: str,
        guard: list[tuple],
        sets: list[str],
        clears: list[str],
        incs: list[str],
        resets: list[str],
        tr_recs: list[str],
        tr_clr_recs: list[str],
        actor_u: str | None,
    ) -> list:
        rel: list = [
            "and",
            ["cur", "wf_state", "st_" + src],
            _sx_guard(guard, counters, users, user_roles, actor=actor_u),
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
                rel.append(["or", *[["and", ["cur", var, v], ["next", var, v + 1]] for v in range(cmax)]])
            elif c in resets:
                rel.append(["next", var, 0])
            else:
                rel.append(_sx_keep(var, list(range(cmax + 1))))
        for s in records:
            var = "rec_" + s
            if actor_u is not None and s in tr_recs:
                rel.append(["next", var, "u_" + actor_u])
            elif s in tr_clr_recs:
                rel.append(["next", var, "u_none"])
            else:
                rel.append(_sx_keep(var, rec_xry_vals))
        return rel

    transitions: list[dict] = []
    for tname, src, dst, tr_roles, guard, sets, clears, incs, resets, tr_recs, tr_clr_recs in prog["transitions"]:
        if users:
            elig = [u for u in users if set(user_roles[u]) & set(tr_roles)]
            if not elig:
                transitions.append(
                    {"name": "act_" + tname, "label": f"{tname} by {','.join(tr_roles)}", "rel": False}
                )
                continue
            for u in elig:
                act_name = f"act_{len(tname)}_{tname}__{u}"
                label = f"{tname} by {u} ({','.join(user_roles[u])})"
                if (u, tname) in denied or any((r, tname) in denied for r in user_roles[u]):
                    transitions.append({"name": act_name, "label": label, "rel": False})
                    continue
                transitions.append(
                    {
                        "name": act_name,
                        "label": label,
                        "rel": _build_rel(src, dst, guard, sets, clears, incs, resets, tr_recs, tr_clr_recs, u),
                    }
                )
            continue

        role = tr_roles[0]
        label = f"{tname} by {role}"
        if (role, tname) in denied:
            transitions.append({"name": "act_" + tname, "label": label, "rel": False})
            continue
        transitions.append(
            {
                "name": "act_" + tname,
                "label": label,
                "rel": _build_rel(src, dst, guard, sets, clears, incs, resets, tr_recs, tr_clr_recs, None),
            }
        )

    bad: list = ["or"]
    for _origin, kind, target, g in prog["checks"]:
        if kind == "separate":
            s1, s2 = target
            bad.append(
                ["or", *[["and", ["cur", "rec_" + s1, "u_" + u], ["cur", "rec_" + s2, "u_" + u]] for u in users]]
            )
        else:
            lhs = ["cur", "wf_state", "st_" + target] if kind == "state" else ["cur", "flg_" + target, True]
            bad.append(["and", lhs, _sx_guard(g, counters, users, user_roles)])

    return {
        "mode": "bmc",
        "horizon": prog["horizon"],
        "vars": variables,
        "init": init,
        "assume": assume,
        "transitions": transitions,
        "bad": bad,
    }
