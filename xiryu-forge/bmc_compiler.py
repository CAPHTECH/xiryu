"""`.xry` -> CNF.

The spec is parsed and validated once (`parse_spec`). Every surface literal is resolved
against the declaration table to a *typed atom*:

    (name, None)   boolean `var name`
    (name, value)  enum member (str) or int value (int) of `enum name` / `int name`

Each atom gets one slot per step, so the CNF variable of (step t, atom) is
`t * len(atoms) + slot + 1`; auxiliary variables (forbid selectors, loop selectors) come
after all state slots. The allocation is injective by construction: no two distinct
atoms, and no atom and auxiliary variable, share a CNF variable, whatever the spelling
of the names (there is no string mangling such as `name__value`). `CompiledCNF.decode_state`
is the exact inverse used to display traces.

Phases are built lazily (`iter_phases`), one depth at a time, so a caller that stops at
the first terminal result never constructs the deeper formulas.
"""
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

MODES = ("bmc", "induction", "ltl")
# Largest number of values of one `enum` / `int` declaration. The one-hot encoding adds
# n*(n-1)/2 at-most-one clauses per declaration and step (523,776 at 1024), so wider
# domains are rejected as a SPEC ERROR, checked arithmetically before anything is built.
MAX_DOMAIN_VALUES = 1024
# Words of the expression syntax; a declaration with one of these names would be ambiguous.
RESERVED = frozenset({"not", "and", "or", "next"})


class XrySpecError(ValueError):
    """The .xry text is invalid or uses an unsupported form. Subclass of ValueError
    so existing `except ValueError` callers keep working."""


_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENUM_VALUE_RE = re.compile(r"[A-Za-z0-9_]+")
_INT_VALUE_RE = re.compile(r"-?\d+")
_VALUE_TOKEN_RE = re.compile(r"-?[A-Za-z0-9_]*")
_NEXT_RE = re.compile(r"(?<![A-Za-z0-9_])next\.")
_INT_DECL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s+(-?\d+)\.\.(-?\d+)")

_SUPPORTED_FORMS = "(supported: literal, `A or B`, `A and B -> C or D`, `not (A and B)`)"


@dataclass(frozen=True)
class Decl:
    name: str
    kind: str  # "bool" | "enum" | "int"
    values: tuple = ()  # enum: member names (str); int: lo..hi (int); bool: ()


# A literal: (positive, is_next, atom). An atom is (decl name, None | value).
Lit = tuple


@dataclass
class Spec:
    mode: str
    steps: int
    decls: tuple
    atoms: tuple
    inits: list  # clauses (tuples of Lit) at step 0
    rules: list  # clauses at every step (includes the enum/int exactly-one constraints)
    transitions: list  # clauses at t = 0..steps-1, `next.` = t+1
    forbids: list  # each: list of Lit (conjunction)
    eventuallies: list  # each: list of Lit (disjunction of goals)
    always_eventuallies: list  # each: (trigger conjunction, goal disjunction)


@dataclass
class CompiledCNF:
    steps: int
    decls: tuple
    atoms: tuple
    num_vars: int
    clauses: list
    loop_vars: dict = field(default_factory=dict)

    def __post_init__(self):
        self._slot = {a: i for i, a in enumerate(self.atoms)}

    def atom_id(self, t: int, atom) -> int:
        return t * len(self.atoms) + self._slot[atom] + 1

    def decode_state(self, assignment: Mapping, t: int) -> dict:
        """Exact inverse of the atom allocation at step t: {name: bool | enum str | int}.
        Raises ValueError if an enum/int does not have exactly one value set."""
        state = {}
        for d in self.decls:
            if d.kind == "bool":
                state[d.name] = bool(assignment[self.atom_id(t, (d.name, None))])
            else:
                on = [v for v in d.values if assignment[self.atom_id(t, (d.name, v))]]
                if len(on) != 1:
                    raise ValueError(f"step {t}: {d.kind} {d.name!r} has {len(on)} values set")
                state[d.name] = on[0]
        return state


def _decl_name(name: str, line: str, decls: dict) -> str:
    name = name.strip()
    if not _NAME_RE.fullmatch(name):
        raise XrySpecError(f"Invalid name {name!r} in {line!r} (use letters, digits and _)")
    if name in RESERVED:
        raise XrySpecError(f"{name!r} is a reserved word and cannot be declared: {line!r}")
    if name in decls:
        raise XrySpecError(
            f"{name!r} is already declared ({line!r}); each var/enum/int name may be declared once"
        )
    return name


def _parse_lit(token: str, decls: dict) -> Lit:
    original = token = token.strip()
    positive = True
    if token.startswith("not "):
        positive = False
        token = token[4:].strip()
    is_next = False
    if token.startswith("next."):
        is_next = True
        token = token[5:].strip()
        if token.startswith("not ") or token == "not":
            raise XrySpecError(f"Invalid literal {original!r}: write `not next.x`, not `next.not x`")
    value = None
    if "==" in token:
        name, value = (s.strip() for s in token.split("==", 1))
    elif "!=" in token:
        positive = not positive
        name, value = (s.strip() for s in token.split("!=", 1))
    else:
        name = token
    if not _NAME_RE.fullmatch(name) or (value is not None and not _VALUE_TOKEN_RE.fullmatch(value)):
        raise XrySpecError(f"Unsupported literal or expression form {original!r} {_SUPPORTED_FORMS}")
    decl = decls.get(name)
    if decl is None:
        raise XrySpecError(f"Undeclared variable {name!r} in {original!r}")
    if value is None:
        if decl.kind != "bool":
            raise XrySpecError(
                f"{name!r} is an enum/int; compare it with a value (`{name}==v` / `{name}!=v`) in {original!r}"
            )
        return (positive, is_next, (name, None))
    if decl.kind == "bool":
        raise XrySpecError(
            f"Unknown value or unsupported comparison in {original!r}: {name!r} is a boolean `var`, "
            "not an enum/int (comparing two variables is not supported)"
        )
    if decl.kind == "int":
        typed = int(value) if _INT_VALUE_RE.fullmatch(value) else None
    else:
        typed = value
    if typed is None or typed not in decl.values:
        raise XrySpecError(
            f"Unknown value or unsupported comparison in {original!r}: {value!r} is not a declared value "
            f"of {decl.kind} {name!r} (comparing two variables is not supported)"
        )
    return (positive, is_next, (name, typed))


def _neg(lit: Lit) -> Lit:
    return (not lit[0], lit[1], lit[2])


def _parse_clause(expr: str, decls: dict) -> tuple:
    """One expression -> one clause (tuple of literals)."""
    if expr.startswith("not (") and expr.endswith(")"):
        return tuple(_neg(_parse_lit(tok, decls)) for tok in expr[5:-1].split(" and "))
    if "->" in expr:
        lhs, rhs = expr.split("->", 1)
        return tuple(_neg(_parse_lit(tok, decls)) for tok in lhs.split(" and ")) + tuple(
            _parse_lit(tok, decls) for tok in rhs.split(" or ")
        )
    if " or " in expr:
        return tuple(_parse_lit(tok, decls) for tok in expr.split(" or "))
    return (_parse_lit(expr, decls),)


def _check_width(name: str, width: int, line: str) -> None:
    if width > MAX_DOMAIN_VALUES:
        shown = line if len(line) <= 80 else line[:77] + "..."
        count = str(width) if width < 10**15 else "too many"
        raise XrySpecError(
            f"{name!r} has {count} values; an enum/int may have at most {MAX_DOMAIN_VALUES}: {shown!r}"
        )


def _exactly_one(name: str, values) -> list:
    atoms = [(name, v) for v in values]
    clauses = [tuple((True, False, a) for a in atoms)]  # at least one
    for i in range(len(atoms)):
        for j in range(i + 1, len(atoms)):
            clauses.append(((False, False, atoms[i]), (False, False, atoms[j])))  # at most one
    return clauses


def parse_spec(xry_text: str) -> Spec:
    """Parse and fully validate a spec (every expression is resolved against the
    declarations, independent of `steps`). Raises XrySpecError."""
    steps = 0
    mode = "bmc"
    decls: dict[str, Decl] = {}
    raw: dict[str, list[str]] = {k: [] for k in
                                 ("init", "rule", "trans", "forbid", "eventually", "always_eventually")}
    one_hot: list = []

    for line_raw in xry_text.splitlines():
        line = line_raw.strip()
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
            name = _decl_name(line[4:], line, decls)
            decls[name] = Decl(name, "bool")
        elif line.startswith("enum "):
            if "=" not in line:
                raise XrySpecError(f"`enum` needs the form `enum <name> = v1 | v2 ...`: {line!r}")
            lhs, rhs = line[5:].split("=", 1)
            name = _decl_name(lhs, line, decls)
            vals = [v.strip() for v in rhs.split("|")]
            _check_width(name, len(vals), line)
            for i, v in enumerate(vals):
                # values may start with a digit (`s==1`); letters, digits and _ only
                if not _ENUM_VALUE_RE.fullmatch(v):
                    raise XrySpecError(f"Invalid enum value {v!r} in {line!r}")
                if v in vals[:i]:
                    raise XrySpecError(f"duplicate value {v!r} in enum {name!r}: {line!r}")
            decls[name] = Decl(name, "enum", tuple(vals))
            one_hot += _exactly_one(name, vals)
        elif line.startswith("int "):
            m = _INT_DECL_RE.fullmatch(line[4:].strip())
            if not m or int(m.group(2)) > int(m.group(3)):
                raise XrySpecError(f"`int` needs the form `int <name> lo..hi` with lo <= hi: {line!r}")
            name = _decl_name(m.group(1), line, decls)
            lo, hi = int(m.group(2)), int(m.group(3))
            _check_width(name, hi - lo + 1, line)
            vals = tuple(range(lo, hi + 1))
            decls[name] = Decl(name, "int", vals)
            one_hot += _exactly_one(name, vals)
        else:
            for kw in raw:
                if line.startswith(kw + " "):
                    raw[kw].append(line[len(kw) + 1:].strip())
                    break
            else:
                raise XrySpecError(f"Unsupported syntax: {line}")

    for kind in ("init", "forbid", "eventually", "always_eventually", "rule"):
        for expr in raw[kind]:
            if _NEXT_RE.search(expr):
                raise XrySpecError(f"`next.` is only allowed in `trans`, not in `{kind} {expr}`")
    forbids_raw, ev_raw, ae_raw = raw["forbid"], raw["eventually"], raw["always_eventually"]
    # A property that does not belong to the selected mode would otherwise be ignored
    # silently and the spec reported as VERIFIED.
    if mode in ("bmc", "induction") and (ev_raw or ae_raw):
        raise XrySpecError(f"`eventually`/`always_eventually` require `mode ltl` (mode is {mode})")
    if mode == "ltl" and forbids_raw:
        raise XrySpecError("`forbid` is a safety property; use `mode bmc` or `mode induction`")
    if mode in ("bmc", "induction") and not forbids_raw:
        # Otherwise the CNF contains an empty clause and the spec is reported VERIFIED
        # although nothing was checked (e.g. an empty file).
        raise XrySpecError(f"`mode {mode}` needs at least one `forbid` property; nothing to verify")

    inits = [_parse_clause(e, decls) for e in raw["init"]]
    rules = one_hot + [_parse_clause(e, decls) for e in raw["rule"]]
    transitions = [_parse_clause(e, decls) for e in raw["trans"]]
    forbids = [[_parse_lit(tok, decls) for tok in e.split(" and ")] for e in forbids_raw]
    eventuallies = [[_parse_lit(tok, decls) for tok in e.split(" or ")] for e in ev_raw]
    always_eventuallies = []
    for expr in ae_raw:
        if "->" not in expr:
            raise XrySpecError(f"`always_eventually` needs the form `<trig> -> <g1> or <g2> ...`: {expr!r}")
        trig_str, goal_str = expr.split("->", 1)
        always_eventuallies.append((
            [_parse_lit(tok, decls) for tok in trig_str.split(" and ")],
            [_parse_lit(tok, decls) for tok in goal_str.split(" or ")],
        ))
    if mode == "ltl":
        if steps < 1:
            raise XrySpecError("LTL mode requires steps >= 1 for lasso loop detection.")
        if not (eventuallies or always_eventuallies):
            raise XrySpecError("LTL mode requires at least one 'eventually' or 'always_eventually'.")

    decl_list = tuple(decls.values())
    atoms = tuple(
        a for d in decl_list for a in ([(d.name, None)] if d.kind == "bool" else [(d.name, v) for v in d.values])
    )
    return Spec(mode, steps, decl_list, atoms, inits, rules, transitions, forbids, eventuallies,
                always_eventuallies)


def _build_base_system(steps: int, spec: Spec, include_init: bool):
    """State variables for steps 0..steps, `init` (optional), `rule`s at every step and
    `trans` for t = 0..steps-1. Returns (next free variable id, lit_id, clauses)."""
    width = len(spec.atoms)
    slot = {a: i for i, a in enumerate(spec.atoms)}

    def lit_id(t: int, lit: Lit) -> int:
        positive, is_next, atom = lit
        vid = (t + 1 if is_next else t) * width + slot[atom] + 1
        return vid if positive else -vid

    clauses: list[list[int]] = []
    if include_init:
        for clause in spec.inits:
            clauses.append([lit_id(0, l) for l in clause])
    for t in range(steps + 1):
        for clause in spec.rules:
            clauses.append([lit_id(t, l) for l in clause])
    for t in range(steps):
        for clause in spec.transitions:
            clauses.append([lit_id(t, l) for l in clause])

    return (steps + 1) * width + 1, lit_id, clauses


def _compiled(spec: Spec, steps: int, next_id: int, clauses, loop_vars=None) -> CompiledCNF:
    return CompiledCNF(steps=steps, decls=spec.decls, atoms=spec.atoms, num_vars=next_id - 1,
                       clauses=clauses, loop_vars=loop_vars or {})


def _build_ltl_lasso_cnf(spec: Spec) -> CompiledCNF:
    steps = spec.steps
    next_id, lit_id, clauses = _build_base_system(steps, spec, include_init=True)
    width = len(spec.atoms)

    # Lasso convention: state `steps` equals the loop-start state l < steps (every state
    # bit), so the run s_0 .. s_{steps-1} repeats s_l .. s_{steps-1} forever.
    loop_vars: dict[int, int] = {}
    for l in range(steps):
        lv = next_id
        next_id += 1
        loop_vars[l] = lv
        for i in range(width):
            vl = l * width + i + 1
            vk = steps * width + i + 1
            clauses.append([-lv, -vl, vk])
            clauses.append([-lv, vl, -vk])

    clauses.append(list(loop_vars.values()))
    # Exactly one loop start: the runner reports the true loop variable as loop_start,
    # which must be the loop the violated property was checked against.
    lvs = list(loop_vars.values())
    for i in range(len(lvs)):
        for j in range(i + 1, len(lvs)):
            clauses.append([-lvs[i], -lvs[j]])

    bad_vars: list[int] = []

    for goals in spec.eventuallies:
        bv = next_id
        next_id += 1
        bad_vars.append(bv)
        for t in range(steps + 1):
            for g in goals:
                clauses.append([-bv, -lit_id(t, g)])

    for trigs, goals in spec.always_eventuallies:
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

    clauses.append(bad_vars)
    return _compiled(spec, steps, next_id, clauses, loop_vars)


def _build_safety(spec: Spec, k: int, include_init: bool, inductive_step: bool) -> CompiledCNF:
    next_id, lit_id, clauses = _build_base_system(k, spec, include_init)
    if inductive_step:
        # k+1 states without init: no forbid holds at 0..k-1, some forbid holds at k.
        for terms in spec.forbids:
            for t in range(k):
                clauses.append([-lit_id(t, term) for term in terms])
    # Bad state exactly at the last step k (of a k-transition run from init in the base
    # case). Shallower depths are separate phases, so a forbidden state reached at depth
    # t < steps is found even if the run cannot be extended to `steps` transitions.
    bad_vars = []
    for terms in spec.forbids:
        bv = next_id
        next_id += 1
        bad_vars.append(bv)
        for term in terms:
            clauses.append([-bv, lit_id(k, term)])
    clauses.append(bad_vars)
    return _compiled(spec, k, next_id, clauses)


def iter_phases(spec: Spec) -> Iterator[tuple[str, CompiledCNF]]:
    """Yield (phase name, CNF) lazily, in solving order. A phase is built only when the
    caller asks for it, so stopping at a terminal result skips the deeper formulas."""
    if spec.mode == "ltl":
        yield "ltl_lasso", _build_ltl_lasso_cnf(spec)
        return
    base_name = "bmc" if spec.mode == "bmc" else "base_case"
    for d in range(spec.steps + 1):
        yield base_name, _build_safety(spec, d, True, False)
    if spec.mode == "induction":
        yield "inductive_step", _build_safety(spec, spec.steps + 1, False, True)


def sanity_cnf(spec: Spec) -> CompiledCNF:
    """CNF of `init` and all `rule`s at step 0. It is expected to be SATISFIABLE; if it
    is UNSAT the constraints are contradictory and every safety/liveness verdict of the
    spec is vacuously VERIFIED. (The runner must interpret SAT as OK here, the opposite
    of the verification phases, so it is not one of `iter_phases`.)"""
    next_id, _, clauses = _build_base_system(0, spec, include_init=True)
    return _compiled(spec, 0, next_id, clauses)
