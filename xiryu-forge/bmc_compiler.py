import re
from dataclasses import dataclass, field

MODES = ("bmc", "induction", "ltl")


class XrySpecError(ValueError):
    """The .xry text is invalid or uses an unsupported form. Subclass of ValueError
    so existing `except ValueError` callers keep working."""

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NEXT_RE = re.compile(r"(?<![A-Za-z0-9_])next\.")
_INT_DECL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s+(-?\d+)\.\.(-?\d+)")


def _decl_name(name: str, line: str) -> str:
    name = name.strip()
    if not _NAME_RE.fullmatch(name):
        raise XrySpecError(f"Invalid name {name!r} in {line!r} (use letters, digits and _)")
    return name


@dataclass
class CompiledCNF:
    steps: int
    vars_list: list[str]
    num_vars: int
    clauses: list[list[int]]
    id_map: dict[tuple[int, str], int] = field(default_factory=dict)
    loop_vars: dict[int, int] = field(default_factory=dict)


def _expand_sugar(xry_text: str):
    steps = 0
    mode = "bmc"  # "bmc" | "induction" | "ltl"
    vars_list: list[str] = []
    inits: list[str] = []
    rules: list[str] = []
    transitions: list[str] = []
    forbids: list[str] = []
    eventuallies: list[str] = []
    always_eventuallies: list[str] = []

    def add_var(name: str) -> None:
        if name not in vars_list:
            vars_list.append(name)

    def add_exactly_one(names: list[str]) -> None:
        rules.append(" or ".join(names))
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                rules.append(f"not ({names[i]} and {names[j]})")

    for raw in xry_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("mode "):
            mode = line[5:].strip()
            if mode not in MODES:
                raise XrySpecError(f"Unknown mode {mode!r} (expected one of: {', '.join(MODES)})")
        elif line.startswith("steps "):
            arg = line[6:].strip()
            # A negative value would produce zero verification phases, i.e. VERIFIED
            # without any check, so only non-negative decimal integers are accepted.
            if not (arg.isascii() and arg.isdigit()):
                raise XrySpecError(f"`steps` needs a non-negative integer: {line!r}")
            steps = int(arg)
        elif line.startswith("var "):
            add_var(_decl_name(line[4:], line))
        elif line.startswith("enum "):
            if "=" not in line:
                raise XrySpecError(f"`enum` needs the form `enum <name> = v1 | v2 ...`: {line!r}")
            lhs, rhs = line[5:].split("=", 1)
            prefix = _decl_name(lhs, line)
            vals = [v.strip() for v in rhs.split("|")]
            for v in vals:
                # values may start with a number (`s==1`); the expanded name must be a plain name
                if not v or not _NAME_RE.fullmatch(f"{prefix}__{v}"):
                    raise XrySpecError(f"Invalid enum value {v!r} in {line!r}")
            expanded = [f"{prefix}__{v}" for v in vals]
            for v in expanded:
                add_var(v)
            add_exactly_one(expanded)
        elif line.startswith("int "):
            m = _INT_DECL_RE.fullmatch(line[4:].strip())
            if not m or int(m.group(2)) > int(m.group(3)):
                raise XrySpecError(f"`int` needs the form `int <name> lo..hi` with lo <= hi: {line!r}")
            prefix = m.group(1)
            lo, hi = int(m.group(2)), int(m.group(3))
            expanded = [f"{prefix}__{n}" for n in range(lo, hi + 1)]
            for v in expanded:
                add_var(v)
            add_exactly_one(expanded)
        elif line.startswith("init "):
            inits.append(line[5:].strip())
        elif line.startswith("rule "):
            rules.append(line[5:].strip())
        elif line.startswith("trans "):
            transitions.append(line[6:].strip())
        elif line.startswith("forbid "):
            forbids.append(line[7:].strip())
        elif line.startswith("eventually "):
            eventuallies.append(line[11:].strip())
        elif line.startswith("always_eventually "):
            always_eventuallies.append(line[18:].strip())
        else:
            raise XrySpecError(f"Unsupported syntax: {line}")

    for kind, exprs in (("init", inits), ("forbid", forbids), ("eventually", eventuallies),
                        ("always_eventually", always_eventuallies)):
        for expr in exprs:
            if _NEXT_RE.search(expr):
                raise XrySpecError(f"`next.` is only allowed in `trans`, not in `{kind} {expr}`")
    for expr in rules:
        if _NEXT_RE.search(expr):
            raise XrySpecError(f"`next.` is only allowed in `trans`, not in `rule {expr}`")
    # A property that does not belong to the selected mode would otherwise be ignored
    # silently and the spec reported as VERIFIED.
    if mode in ("bmc", "induction") and (eventuallies or always_eventuallies):
        raise XrySpecError(f"`eventually`/`always_eventually` require `mode ltl` (mode is {mode})")
    if mode == "ltl" and forbids:
        raise XrySpecError("`forbid` is a safety property; use `mode bmc` or `mode induction`")
    if mode in ("bmc", "induction") and not forbids:
        # Otherwise the CNF contains an empty clause and the spec is reported VERIFIED
        # although nothing was checked (e.g. an empty file).
        raise XrySpecError(f"`mode {mode}` needs at least one `forbid` property; nothing to verify")

    return steps, mode, vars_list, inits, rules, transitions, forbids, eventuallies, always_eventuallies


def _normalize_token(token: str) -> tuple[bool, bool, str]:
    original = token = token.strip()
    negated = False
    if token.startswith("not "):
        negated = True
        token = token[4:].strip()
    is_next = False
    if token.startswith("next."):
        is_next = True
        token = token[5:].strip()
        if token.startswith("not ") or token == "not":
            raise XrySpecError(f"Invalid literal {original!r}: write `not next.x`, not `next.not x`")
    if "==" in token:
        k, v = token.split("==", 1)
        token = f"{k.strip()}__{v.strip()}"
    elif "!=" in token:
        negated = not negated
        k, v = token.split("!=", 1)
        token = f"{k.strip()}__{v.strip()}"
    if not _NAME_RE.fullmatch(token):
        raise XrySpecError(
            f"Unsupported literal or expression form {original!r} (supported: literal, "
            "`A or B`, `A and B -> C or D`, `not (A and B)`)"
        )
    return negated, is_next, token


def _build_base_system(
    steps: int,
    vars_list: list[str],
    inits: list[str],
    rules: list[str],
    transitions: list[str],
    include_init: bool,
):
    id_map: dict[tuple[int, str], int] = {}
    next_id = 1
    for t in range(steps + 1):
        for v in vars_list:
            id_map[(t, v)] = next_id
            next_id += 1

    def lit_id(t: int, token: str) -> int:
        neg, is_next, name = _normalize_token(token)
        target_t = t + 1 if is_next else t
        if (target_t, name) not in id_map:
            if any(n == name for (_, n) in id_map):
                raise XrySpecError(f"Undefined variable: {name} at step {target_t}")
            if "__" in name:
                base, _, val = name.partition("__")
                raise XrySpecError(
                    f"Unknown value or unsupported comparison in {token.strip()!r}: {val!r} is not a "
                    f"declared value of enum/int {base!r} (comparing two variables is not supported)"
                )
            raise XrySpecError(f"Undeclared variable {name!r} in {token.strip()!r}")
        vid = id_map[(target_t, name)]
        return -vid if neg else vid

    def encode_expr(t: int, expr: str) -> list[int]:
        if expr.startswith("not (") and expr.endswith(")"):
            inner = expr[5:-1]
            return [-lit_id(t, tok) for tok in inner.split(" and ")]
        if "->" in expr:
            lhs, rhs = expr.split("->", 1)
            clause = [-lit_id(t, tok) for tok in lhs.split(" and ")]
            clause += [lit_id(t, tok) for tok in rhs.split(" or ")]
            return clause
        if " or " in expr:
            return [lit_id(t, tok) for tok in expr.split(" or ")]
        return [lit_id(t, expr)]

    clauses: list[list[int]] = []
    if include_init:
        for expr in inits:
            clauses.append(encode_expr(0, expr))
    for t in range(steps + 1):
        for expr in rules:
            clauses.append(encode_expr(t, expr))
    for t in range(steps):
        for expr in transitions:
            clauses.append(encode_expr(t, expr))

    return id_map, next_id, lit_id, clauses


def _build_ltl_lasso_cnf(
    steps: int,
    vars_list: list[str],
    inits: list[str],
    rules: list[str],
    transitions: list[str],
    eventuallies: list[str],
    always_eventuallies: list[str],
) -> CompiledCNF:
    if steps < 1:
        raise XrySpecError("LTL mode requires steps >= 1 for lasso loop detection.")

    id_map, next_id, lit_id, clauses = _build_base_system(
        steps, vars_list, inits, rules, transitions, include_init=True
    )

    loop_vars: dict[int, int] = {}
    for l in range(steps):
        lv = next_id
        next_id += 1
        loop_vars[l] = lv
        for v in vars_list:
            vl = id_map[(l, v)]
            vk = id_map[(steps, v)]
            clauses.append([-lv, -vl, vk])
            clauses.append([-lv, vl, -vk])

    clauses.append(list(loop_vars.values()))
    # Exactly one loop start: the runner reports the first true loop variable as
    # loop_start, which must be the loop the violated property was checked against.
    lvs = list(loop_vars.values())
    for i in range(len(lvs)):
        for j in range(i + 1, len(lvs)):
            clauses.append([-lvs[i], -lvs[j]])

    bad_vars: list[int] = []

    for expr in eventuallies:
        goals = [tok.strip() for tok in expr.split(" or ")]
        bv = next_id
        next_id += 1
        bad_vars.append(bv)
        for t in range(steps + 1):
            for g in goals:
                clauses.append([-bv, -lit_id(t, g)])

    for expr in always_eventuallies:
        trig_str, goal_str = expr.split("->", 1)
        trigs = [tok.strip() for tok in trig_str.split(" and ")]
        goals = [tok.strip() for tok in goal_str.split(" or ")]

        for l in range(steps):
            lv = loop_vars[l]
            for t in range(steps + 1):
                bv = next_id
                next_id += 1
                bad_vars.append(bv)
                clauses.append([-bv, lv])
                for tr in trigs:
                    clauses.append([-bv, lit_id(t, tr)])
                forbidden_start = min(t, l) if t >= l else t
                for s in range(forbidden_start, steps + 1):
                    for g in goals:
                        clauses.append([-bv, -lit_id(s, g)])

    if not bad_vars:
        raise XrySpecError("LTL mode requires at least one 'eventually' or 'always_eventually'.")
    clauses.append(bad_vars)

    return CompiledCNF(
        steps=steps,
        vars_list=vars_list,
        num_vars=next_id - 1,
        clauses=clauses,
        id_map=id_map,
        loop_vars=loop_vars,
    )


def compile_xry(xry_text: str) -> tuple[str, list[tuple[str, CompiledCNF]]]:
    steps, mode, vars_list, inits, rules, transitions, forbids, eventuallies, always_eventuallies = _expand_sugar(xry_text)

    # Validate every expression once, independent of `steps` (with `steps 0` the
    # transitions would otherwise never be parsed and syntax errors would go unnoticed).
    _, _, check_lit, _ = _build_base_system(1, vars_list, inits, rules, transitions, include_init=True)
    for expr in forbids:
        for tok in expr.split(" and "):
            check_lit(0, tok)
    for expr in eventuallies:
        for tok in expr.split(" or "):
            check_lit(0, tok)
    for expr in always_eventuallies:
        if "->" not in expr:
            raise XrySpecError(f"`always_eventually` needs the form `<trig> -> <g1> or <g2> ...`: {expr!r}")
        trig_str, goal_str = expr.split("->", 1)
        for tok in trig_str.split(" and ") + goal_str.split(" or "):
            check_lit(0, tok)

    if mode == "ltl":
        ltl_cnf = _build_ltl_lasso_cnf(
            steps, vars_list, inits, rules, transitions, eventuallies, always_eventuallies
        )
        return mode, [("ltl_lasso", ltl_cnf)]

    def build_safety(k: int, include_init: bool, inductive_step: bool) -> CompiledCNF:
        id_map, next_id, lit_id, clauses = _build_base_system(
            k, vars_list, inits, rules, transitions, include_init
        )
        if not inductive_step:
            # Bad state exactly at the last step k of a k-transition run from init.
            # Shallower depths are separate phases, so a forbidden state reached at depth
            # t < steps is found even if the run cannot be extended to `steps` transitions.
            bad_vars = []
            for expr in forbids:
                terms = [tok.strip() for tok in expr.split(" and ")]
                bv = next_id
                next_id += 1
                bad_vars.append(bv)
                for term in terms:
                    clauses.append([-bv, lit_id(k, term)])
            clauses.append(bad_vars)
        else:
            for expr in forbids:
                terms = [tok.strip() for tok in expr.split(" and ")]
                for t in range(k):
                    clauses.append([-lit_id(t, term) for term in terms])
            bad_vars = []
            for expr in forbids:
                terms = [tok.strip() for tok in expr.split(" and ")]
                bv = next_id
                next_id += 1
                bad_vars.append(bv)
                for term in terms:
                    clauses.append([-bv, lit_id(k, term)])
            clauses.append(bad_vars)
        return CompiledCNF(steps=k, vars_list=vars_list, num_vars=next_id - 1, clauses=clauses, id_map=id_map)

    if mode == "induction":
        return mode, [("base_case", build_safety(d, True, False)) for d in range(steps + 1)] + [
            ("inductive_step", build_safety(steps + 1, False, True)),
        ]
    return mode, [("bmc", build_safety(d, True, False)) for d in range(steps + 1)]


def compile_sanity_check(xry_text: str) -> CompiledCNF:
    """CNF of `init` and all `rule`s at step 0. It is expected to be SATISFIABLE; if it
    is UNSAT the constraints are contradictory and every safety/liveness verdict of the
    spec is vacuously VERIFIED. (The runner must interpret SAT as OK here, the opposite
    of the verification phases, so it is not part of compile_xry's phase list.)"""
    steps, mode, vars_list, inits, rules, transitions, *_ = _expand_sugar(xry_text)
    id_map, next_id, _, clauses = _build_base_system(0, vars_list, inits, rules, [], include_init=True)
    return CompiledCNF(steps=0, vars_list=vars_list, num_vars=next_id - 1, clauses=clauses, id_map=id_map)
