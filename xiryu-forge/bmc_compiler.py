from dataclasses import dataclass, field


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
        elif line.startswith("steps "):
            steps = int(line[6:].strip())
        elif line.startswith("var "):
            add_var(line[4:].strip())
        elif line.startswith("enum "):
            lhs, rhs = line[5:].split("=", 1)
            prefix = lhs.strip()
            vals = [v.strip() for v in rhs.split("|")]
            expanded = [f"{prefix}__{v}" for v in vals]
            for v in expanded:
                add_var(v)
            add_exactly_one(expanded)
        elif line.startswith("int "):
            parts = line[4:].split()
            prefix = parts[0].strip()
            lo, hi = map(int, parts[1].split(".."))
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
            raise ValueError(f"Unsupported syntax: {line}")

    return steps, mode, vars_list, inits, rules, transitions, forbids, eventuallies, always_eventuallies


def _normalize_token(token: str) -> tuple[bool, bool, str]:
    token = token.strip()
    negated = False
    if token.startswith("not "):
        negated = True
        token = token[4:].strip()
    is_next = False
    if token.startswith("next."):
        is_next = True
        token = token[5:].strip()
    if "==" in token:
        k, v = token.split("==", 1)
        token = f"{k.strip()}__{v.strip()}"
    elif "!=" in token:
        negated = not negated
        k, v = token.split("!=", 1)
        token = f"{k.strip()}__{v.strip()}"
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
            raise ValueError(f"Undefined variable: {name} at step {target_t}")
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
        raise ValueError("LTL mode requires steps >= 1 for lasso loop detection.")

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
        raise ValueError("LTL mode requires at least one 'eventually' or 'always_eventually'.")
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
            bad_vars = []
            for expr in forbids:
                terms = [tok.strip() for tok in expr.split(" and ")]
                for t in range(k + 1):
                    bv = next_id
                    next_id += 1
                    bad_vars.append(bv)
                    for term in terms:
                        clauses.append([-bv, lit_id(t, term)])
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
        return mode, [
            ("base_case", build_safety(steps, True, False)),
            ("inductive_step", build_safety(steps + 1, False, True)),
        ]
    return mode, [("bmc", build_safety(steps, True, False))]
