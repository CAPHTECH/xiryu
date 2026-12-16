"""`.xry` -> CNF.

The spec is parsed and validated once (`parse_spec`). Every surface literal is resolved
against the declaration table to a *typed atom*:

    (name, None)   boolean `var name`
    (name, value)  enum member (str) or int value (int) of `enum name` / `int name`

Each atom gets one slot per step, so the CNF variable of (step t, atom) is
`t * len(atoms) + slot + 1`; auxiliary variables (action selectors, Tseitin nodes,
forbid/loop/completeness selectors) come after all state slots. The allocation is
injective by construction: no two distinct atoms, and no atom and auxiliary variable,
share a CNF variable, whatever the spelling of the names (there is no string mangling
such as `name__value`). `CompiledCNF.decode_state` is the exact inverse used to display
traces.

Phases are built lazily (`iter_phases`), one depth at a time, so a caller that stops at
the first terminal result never constructs the deeper formulas.
"""
import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path


MODES = ("bmc", "induction", "ltl", "ltl_complete")
# Largest number of values of one `enum` / `int` declaration. The one-hot encoding adds
# n*(n-1)/2 at-most-one clauses per declaration and step (523,776 at 1024), so wider
# domains are rejected as a SPEC ERROR, checked arithmetically before anything is built.
MAX_DOMAIN_VALUES = 1024
# Bound on the Cartesian product size when lowering multi-variable integer arithmetic/comparisons.
MAX_INT_CMP_PRODUCT = 4096
# Largest nesting depth of one expression (`_expr_depth`, Issue #126), checked on the tokens
# before any recursive parsing, so deeper input is a SPEC ERROR, not a RecursionError.
MAX_EXPR_DEPTH = 100
# Words of the expression syntax; a declaration with one of these names would be ambiguous.
RESERVED = frozenset({"not", "and", "or", "next", "unchanged", "havoc", "true", "false"})
MAX_CLAUSES_PER_TRANSITION = 250_000
# Internal names of map cells (`@<decl>.<key>`) and indexed-action instances
# (`@a<action>.<key>`). `@` cannot be written in a spec, so they never collide with user names.
_INTERNAL_NAME_RE = re.compile(r"@a?[0-9]+\.[0-9]+")

class XrySpecError(ValueError):
    """The .xry text is invalid or uses an unsupported form. Subclass of ValueError
    so existing `except ValueError` callers keep working."""


class XryLimitError(XrySpecError):
    """A size limit was exceeded. Never swallowed by parser backtracking."""


def _format_loc(line_no: int | None, file: str | None = None) -> str:
    if line_no is None:
        return ""
    return f"{file}:{line_no}" if file else f"line {line_no}"


def _spec_error(msg: str, line_no: int | None = None, file: str | None = None) -> XrySpecError:
    loc = _format_loc(line_no, file)
    if loc:
        return XrySpecError(f"{loc}: {msg}")
    return XrySpecError(msg)



@dataclass(frozen=True)
class SourceLine:
    file: str | None
    line_no: int
    text: str


@dataclass(frozen=True)
class Decl:
    name: str
    kind: str  # "bool" | "enum" | "int"
    values: tuple = ()  # enum: member names (str); int: lo..hi (int); bool: ()


# --------------------------------------------------------------------- Bool AST
@dataclass(frozen=True)
class BoolConst:
    value: bool


@dataclass(frozen=True)
class LitNode:
    positive: bool
    is_next: bool
    atom: tuple  # (decl name, None | value)


@dataclass(frozen=True)
class ActionTaken:
    positive: bool
    name: str


@dataclass(frozen=True)
class NotNode:
    sub: object


@dataclass(frozen=True)
class AndNode:
    items: tuple


@dataclass(frozen=True)
class OrNode:
    items: tuple


@dataclass(frozen=True)
class ImpNode:
    lhs: object
    rhs: object


@dataclass(frozen=True)
class IffNode:
    lhs: object
    rhs: object
    negated: bool = False  # used only in NNF when lhs/rhs are compound


@dataclass(frozen=True)
class HavocNode:
    vars: tuple


# ------------------------------------------------------------------ Action metadata
@dataclass(frozen=True)
class Action:
    name: str
    guard: object
    effect: object
    frame_vars: tuple
    line_no: int
    file: str | None = None


@dataclass(frozen=True)
class MapInfo:
    """A `map` / `set` declaration. Each key is one ordinary variable (a *cell*) whose
    internal name is `@<decl_index>.<key_index>` and whose public name is `name[key]`."""
    name: str
    decl_index: int
    is_set: bool
    key_kind: str  # "int" | "label"
    keys: tuple  # int keys (normalized) or label strings, in declaration order
    value_kind: str  # "bool" | "enum" | "int"
    values: tuple  # as `Decl.values`
    cells: tuple  # internal cell names, parallel to `keys`
    line_no: int
    file: str | None = None

    def public(self, key_index: int) -> str:
        return f"{self.name}[{self.keys[key_index]}]"


@dataclass
class Spec:
    mode: str
    steps: int
    decls: tuple
    atoms: tuple
    inits: list
    rules: list
    transitions: list
    forbids: list
    eventuallies: list
    always_eventuallies: list  # each: (trigger AST, goal AST)
    actions: tuple = ()
    justices: list = field(default_factory=list)
    compassions: list = field(default_factory=list)
    # Finite maps (Issue #119). Empty for specs without `map` / `set`.
    maps: tuple = ()  # MapInfo, in declaration order
    # internal name -> public name, for map cells and indexed-action instances only;
    # every other variable or action name is already public.
    public_names: dict = field(default_factory=dict)
    # internal action name -> (template name, key, line_no, file, parameter name), for indexed-action instances.
    action_origins: dict = field(default_factory=dict)
    # parallel to `inits`: None for an `init` line, else ("default", map name, line_no, file).
    init_origins: list = field(default_factory=list)


def reject_maps(spec: "Spec", command: str) -> None:
    """Fail closed in a command that does not handle maps yet (Issue #119): exit 2, no verdict."""
    if spec.maps:
        raise XrySpecError(
            f"`xiryu {command}` does not support `map` / `set` declarations yet (Issue #119); use `xiryu check`"
        )


def public_name(spec: "Spec", name: str) -> str:
    """The public spelling of a variable or action name of `spec`."""
    return spec.public_names.get(name, name)


def publicize_text(text: str, public_names: Mapping) -> str:
    """Replace every internal map-cell / action-instance name in `text` by its public name."""
    if not public_names or "@" not in text:
        return text
    return _INTERNAL_NAME_RE.sub(lambda m: public_names.get(m.group(0), m.group(0)), text)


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


# ----------------------------------------------------------------------- Helpers
def _walk_ast(node) -> Iterator[object]:
    yield node
    if isinstance(node, NotNode):
        yield from _walk_ast(node.sub)
    elif isinstance(node, (AndNode, OrNode)):
        for item in node.items:
            yield from _walk_ast(item)
    elif isinstance(node, (ImpNode, IffNode)):
        yield from _walk_ast(node.lhs)
        yield from _walk_ast(node.rhs)


def _neg_ast(node):
    if isinstance(node, BoolConst):
        return BoolConst(not node.value)
    if isinstance(node, LitNode):
        return LitNode(not node.positive, node.is_next, node.atom)
    if isinstance(node, ActionTaken):
        return ActionTaken(not node.positive, node.name)
    if isinstance(node, NotNode):
        return node.sub
    return NotNode(node)


def _make_unchanged(names: list[str], decls: dict[str, Decl]):
    parts = []
    for name in names:
        decl = decls[name]
        if decl.kind == "bool":
            p0 = LitNode(True, False, (name, None))
            p1 = LitNode(True, True, (name, None))
            n0 = LitNode(False, False, (name, None))
            n1 = LitNode(False, True, (name, None))
            parts.append(ImpNode(p0, p1))
            parts.append(ImpNode(n0, n1))
        else:
            for v in decl.values:
                parts.append(ImpNode(LitNode(True, False, (name, v)), LitNode(True, True, (name, v))))
    return parts[0] if len(parts) == 1 else AndNode(tuple(parts))


def strip_inline_comment(line: str) -> str:
    """Strip a `# ...` comment (if any) from a single spec line."""
    idx = line.find("#")
    return line if idx < 0 else line[:idx]


_SIGN_CONTEXT = frozenset({"(", ",", "==", "!=", "<", "<=", ">", ">=", "+", "-", "and", "or", "not", "!", "->", "<->"})


def _expr_depth(tokens: list[str]) -> int:
    """Nesting depth of an expression, from its tokens (Issue #126; the Rust parsers compute the
    same number with `xiryu_decl_ir::depth::expr_nesting_depth`). A parenthesized group, and the
    whole expression, has depth 1 + (its `->` and `<->` tokens) + the largest, over the operands
    that its own `and` / `or` / `->` / `<->` separate, of (that operand's `not` / `!` / `+` / `-`
    tokens + its deepest group). A `-` that is the sign of an integer literal (directly before
    digits, and at the start or after `(`, `,`, a comparison, `+`, `-`, `and`, `or`, `not`, `!`,
    `->` or `<->`) does not count. An unmatched `)` is ignored and an unclosed `(` ends with the
    expression. Iterative."""
    # Per open group: [`->`/`<->` count, current operand's `not`/`!`/`+`/`-` count,
    # current operand's deepest group, deepest finished operand].
    stack = [[0, 0, 0, 0]]

    def end_group() -> None:
        low, high, child, best = stack.pop()
        stack[-1][2] = max(stack[-1][2], 1 + low + max(best, high + child))

    for i, tok in enumerate(tokens):
        if tok == "(":
            stack.append([0, 0, 0, 0])
        elif tok == ")":
            if len(stack) > 1:
                end_group()
        elif tok in ("and", "or", "->", "<->"):
            group = stack[-1]
            group[3] = max(group[3], group[1] + group[2])
            group[1] = group[2] = 0
            if tok != "and" and tok != "or":
                group[0] += 1
        elif tok in ("not", "!", "+", "-"):
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            sign = (tok == "-" and nxt.isascii() and nxt.isdigit()
                    and (i == 0 or tokens[i - 1] in _SIGN_CONTEXT))
            if not sign:
                stack[-1][1] += 1
    while len(stack) > 1:
        end_group()
    low, high, child, best = stack[0]
    return 1 + low + max(best, high + child)


def _expr_depth_message(depth: int) -> str:
    return (f"Expression nesting depth {depth} exceeds the limit of {MAX_EXPR_DEPTH} "
            "(each `(`, `not`, `->`, `<->`, `+` and `-` adds a level)")


def domain_expr_count(spec: "Spec") -> int:
    """How many leading `spec.rules` are the `_exactly_one` clauses of the enum / int declarations (the rest are
    the user's `rule` / `assume` lines). Moved from structure_audit.py (Issue #137 P2c)."""
    cnt = 0
    for d in spec.decls:
        if d.kind != "bool":
            n = len(d.values)
            cnt += 1 + (n * (n - 1)) // 2
    return cnt

def split_spec_lines(text: str, file: str | None = None) -> list[str]:
    """Split on `\n` only (a trailing `\r` is dropped). `str.splitlines()` would also split
    on U+2028, \\f, \\v, \\x1c-\\x1e and \\x85, so a line that an editor shows as a single
    comment could hide a live directive after such a character. Any control character other
    than tab, and any Unicode line/paragraph separator, is therefore a SPEC ERROR."""
    lines = text.split("\n")
    out = []
    for line_no, line in enumerate(lines, start=1):
        if line.endswith("\r"):
            line = line[:-1]
        for ch in line:
            if (ord(ch) < 32 and ch != "\t") or ch in "\x7f\x85\u2028\u2029":
                raise _spec_error(
                    f"control or line-separator character U+{ord(ch):04X} is not allowed",
                    line_no,
                    file,
                )
        out.append(line)
    return out


def resolve_includes(
    xry_text: str,
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> list[SourceLine]:
    """Expand `include <relpath>` directives recursively, preserving source location."""
    root_base = base_dir.resolve() if base_dir is not None else None
    active: list[Path] = []
    if root_base is not None and source_name is not None:
        active.append((root_base / source_name).resolve())
    seen_done: set[Path] = set()

    def display_name(p: Path) -> str:
        if root_base is not None:
            try:
                return Path(os.path.relpath(p, root_base)).as_posix()
            except ValueError:
                pass
        return str(p)

    def walk_text(text: str, cur_dir: Path | None, cur_file: str | None) -> list[SourceLine]:
        out: list[SourceLine] = []
        for line_no, line_raw in enumerate(split_spec_lines(text, cur_file), start=1):
            trimmed_raw = line_raw.lstrip()
            if trimmed_raw == "include" or trimmed_raw.startswith(("include ", "include\t", "include#")):
                if trimmed_raw.startswith("include#"):
                    raise _spec_error(
                        "invalid '#' in include path; separate trailing comments with whitespace",
                        line_no,
                        cur_file,
                    )
                rest = trimmed_raw[7:]
                hash_idx = rest.find("#")
                if hash_idx >= 0:
                    if hash_idx > 0 and rest[hash_idx - 1].isspace():
                        rest = rest[:hash_idx]
                    else:
                        raise _spec_error(
                            "invalid '#' in include path; separate trailing comments with whitespace",
                            line_no,
                            cur_file,
                        )
                arg = rest.strip()
                if not arg:
                    raise _spec_error("`include` needs a file path: `include <path>`", line_no, cur_file)
                if cur_dir is None:
                    raise _spec_error("`include` requires a file-backed spec", line_no, cur_file)
                target = (cur_dir / arg).resolve()
                if target in active:
                    chain = " -> ".join(display_name(p) for p in [*active, target])
                    raise _spec_error(f"circular include: {chain}", line_no, cur_file)
                if target in seen_done:
                    continue
                try:
                    raw_bytes = target.read_bytes()
                except OSError as e:
                    raise _spec_error(
                        f"cannot include {arg!r}: {e.strerror or e}", line_no, cur_file
                    ) from e
                try:
                    inc_text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as e:
                    raise _spec_error(
                        f"cannot include {arg!r}: not UTF-8 text ({e.reason})", line_no, cur_file
                    ) from e
                active.append(target)
                try:
                    out.extend(walk_text(inc_text, target.parent, display_name(target)))
                finally:
                    active.pop()
                seen_done.add(target)
            else:
                out.append(SourceLine(cur_file, line_no, line_raw))
        return out

    return walk_text(xry_text, base_dir, source_name)


def parse_spec(xry_text: str, base_dir: Path | None = None, source_name: str | None = None) -> Spec:
    """Use the Rust parser. Python retains the IR types and certificate CNF builders."""
    import rust_bridge

    return rust_bridge.parse_spec_rust(xry_text, base_dir, source_name)


DOMAIN_MAPS_UNSUPPORTED = (
    "the domain translator produced a `map` / `set` declaration, which `--domain` does not support yet "
    "(Issue #119)"
)


def declares_maps(xry_text: str) -> bool:
    """Whether `.xry` text (without `include`s) has a `map` or `set` line: the same test the
    parser uses to dispatch the line."""
    return any(strip_inline_comment(raw.rstrip("\r")).strip().startswith(("map ", "set "))
               for raw in xry_text.split("\n"))


# ------------------------------------------------------------ NNF & CNF Emitter
def _is_simple(node) -> bool:
    return isinstance(node, (LitNode, ActionTaken))


def _to_nnf(node, neg: bool = False):
    if isinstance(node, BoolConst):
        return BoolConst(not node.value if neg else node.value)
    if isinstance(node, LitNode):
        return LitNode(not node.positive if neg else node.positive, node.is_next, node.atom)
    if isinstance(node, ActionTaken):
        return ActionTaken(not node.positive if neg else node.positive, node.name)
    if isinstance(node, NotNode):
        return _to_nnf(node.sub, not neg)
    if isinstance(node, ImpNode):
        if not neg:
            return _make_or((_to_nnf(node.lhs, True), _to_nnf(node.rhs, False)))
        return _make_and((_to_nnf(node.lhs, False), _to_nnf(node.rhs, True)))
    if isinstance(node, AndNode):
        items = tuple(_to_nnf(x, neg) for x in node.items)
        return _make_or(items) if neg else _make_and(items)
    if isinstance(node, OrNode):
        items = tuple(_to_nnf(x, neg) for x in node.items)
        return _make_and(items) if neg else _make_or(items)
    if isinstance(node, IffNode):
        if _is_simple(node.lhs) and _is_simple(node.rhs):
            a_pos = _to_nnf(node.lhs, False)
            a_neg = _to_nnf(node.lhs, True)
            b_pos = _to_nnf(node.rhs, False)
            b_neg = _to_nnf(node.rhs, True)
            if not neg:
                return _make_and((_make_or((a_neg, b_pos)), _make_or((a_pos, b_neg))))
            return _make_and((_make_or((a_pos, b_pos)), _make_or((a_neg, b_neg))))
        return IffNode(node.lhs, node.rhs, negated=neg)
    raise TypeError(f"Unexpected AST node: {node!r}")


def _make_and(items: tuple):
    flat = []
    for x in items:
        if isinstance(x, BoolConst):
            if not x.value:
                return BoolConst(False)
            continue
        if isinstance(x, AndNode):
            flat.extend(x.items)
        else:
            flat.append(x)
    if not flat:
        return BoolConst(True)
    return flat[0] if len(flat) == 1 else AndNode(tuple(flat))


def _make_or(items: tuple):
    flat = []
    for x in items:
        if isinstance(x, BoolConst):
            if x.value:
                return BoolConst(True)
            continue
        if isinstance(x, OrNode):
            flat.extend(x.items)
        else:
            flat.append(x)
    if not flat:
        return BoolConst(False)
    return flat[0] if len(flat) == 1 else OrNode(tuple(flat))


class _CNFEmitter:
    def __init__(self, next_id: int, lit_id, act_id, clauses: list[list[int]]):
        self.next_id = next_id
        self.lit_id = lit_id
        self.act_id = act_id
        self.clauses = clauses

    def fresh(self) -> int:
        v = self.next_id
        self.next_id += 1
        return v

    def _leaf_id(self, node, t: int) -> int:
        if isinstance(node, LitNode):
            return self.lit_id(t, node)
        return self.act_id(t, node)

    def _tseitin_bool(self, ast, t: int) -> int:
        """Allocate fresh variable z and emit z <-> ast at step t."""
        z = self.fresh()
        self.emit_implies([-z], _to_nnf(ast, False), t)
        self.emit_implies([z], _to_nnf(ast, True), t)
        return z

    def emit_implies(self, guards: list[int], nnf_node, t: int) -> None:
        """Emit clauses enforcing (AND(-g for g in guards)) -> nnf_node at step t."""
        if isinstance(nnf_node, BoolConst):
            if not nnf_node.value:
                self.clauses.append(list(guards))
            return
        if isinstance(nnf_node, (LitNode, ActionTaken)):
            self.clauses.append([*guards, self._leaf_id(nnf_node, t)])
            return
        if isinstance(nnf_node, AndNode):
            if len(guards) > 1 and len(nnf_node.items) > 1:
                g = self.fresh()
                self.clauses.append([*guards, g])
                guards = [-g]
            for item in nnf_node.items:
                self.emit_implies(guards, item, t)
            return
        if isinstance(nnf_node, OrNode):
            simple_lits = []
            compounds = []
            for item in nnf_node.items:
                if isinstance(item, BoolConst):
                    if item.value:
                        return
                elif isinstance(item, (LitNode, ActionTaken)):
                    simple_lits.append(self._leaf_id(item, t))
                else:
                    compounds.append(item)
            if not compounds:
                self.clauses.append([*guards, *simple_lits])
                return
            if (
                len(compounds) == 1
                and isinstance(compounds[0], AndNode)
                and all(isinstance(c, (LitNode, ActionTaken)) for c in compounds[0].items)
                and len(guards) + len(simple_lits) <= 4
            ):
                base = [*guards, *simple_lits]
                for child in compounds[0].items:
                    self.clauses.append([*base, self._leaf_id(child, t)])
                return
            z_vars = []
            for comp in compounds:
                z = self.fresh()
                z_vars.append(z)
                self.emit_implies([-z], comp, t)
            self.clauses.append([*guards, *simple_lits, *z_vars])
            return
        if isinstance(nnf_node, IffNode):
            za = self._tseitin_bool(nnf_node.lhs, t)
            zb = self._tseitin_bool(nnf_node.rhs, t)
            if not nnf_node.negated:
                self.clauses.append([*guards, -za, zb])
                self.clauses.append([*guards, za, -zb])
            else:
                self.clauses.append([*guards, za, zb])
                self.clauses.append([*guards, -za, -zb])
            return
        raise TypeError(f"Unexpected NNF node: {nnf_node!r}")


# --------------------------------------------------------------- CNF Builders
def _build_base_system(steps: int, spec: Spec, include_init: bool):
    """State variables for steps 0..steps, `init` (optional), `rule`s at every step,
    `trans` and `action`s for t = 0..steps-1.
    Returns (next free variable id, lit_id, clauses, act_id)."""
    width = len(spec.atoms)
    slot = {a: i for i, a in enumerate(spec.atoms)}

    def lit_id(t: int, lit: LitNode) -> int:
        vid = (t + 1 if lit.is_next else t) * width + slot[lit.atom] + 1
        return vid if lit.positive else -vid

    clauses: list[list[int]] = []
    next_id = (steps + 1) * width + 1

    act_vars: dict[tuple[int, str], int] = {}
    if spec.actions and steps > 0:
        for t in range(steps):
            for act in spec.actions:
                act_vars[(t, act.name)] = next_id
                next_id += 1

    def act_id(t: int, node: ActionTaken) -> int:
        vid = act_vars[(t, node.name)]
        return vid if node.positive else -vid

    emitter = _CNFEmitter(next_id, lit_id, act_id, clauses)

    if include_init:
        for expr in spec.inits:
            emitter.emit_implies([], _to_nnf(expr), 0)
    for t in range(steps + 1):
        for expr in spec.rules:
            emitter.emit_implies([], _to_nnf(expr), t)
    for t in range(steps):
        for expr in spec.transitions:
            emitter.emit_implies([], _to_nnf(expr), t)
        if spec.actions:
            step_acts = [act_vars[(t, act.name)] for act in spec.actions]
            clauses.append(step_acts)  # at least one action taken per step
            for i in range(len(step_acts)):
                for j in range(i + 1, len(step_acts)):
                    clauses.append([-step_acts[i], -step_acts[j]])  # at most one action per step
            for act in spec.actions:
                av = act_vars[(t, act.name)]
                emitter.emit_implies([-av], _to_nnf(act.guard), t)
                emitter.emit_implies([-av], _to_nnf(act.effect), t)

    return emitter.next_id, lit_id, clauses, act_id


def _compiled(spec: Spec, steps: int, next_id: int, clauses, loop_vars=None) -> CompiledCNF:
    return CompiledCNF(
        steps=steps,
        decls=spec.decls,
        atoms=spec.atoms,
        num_vars=next_id - 1,
        clauses=clauses,
        loop_vars=loop_vars or {},
    )


def _build_ltl_lasso_cnf(spec: Spec, with_property: bool = True) -> CompiledCNF:
    steps = spec.steps
    next_id, lit_id, clauses, act_id = _build_base_system(steps, spec, include_init=True)
    emitter = _CNFEmitter(next_id, lit_id, act_id, clauses)
    width = len(spec.atoms)

    # Lasso convention: state `steps` equals the loop-start state l < steps (every state
    # bit), so the run s_0 .. s_{steps-1} repeats s_l .. s_{steps-1} forever.
    loop_vars: dict[int, int] = {}
    for l in range(steps):
        lv = emitter.fresh()
        loop_vars[l] = lv
        for i in range(width):
            vl = l * width + i + 1
            vk = steps * width + i + 1
            clauses.append([-lv, -vl, vk])
            clauses.append([-lv, vl, -vk])

    clauses.append(list(loop_vars.values()))
    lvs = list(loop_vars.values())
    for i in range(len(lvs)):
        for j in range(i + 1, len(lvs)):
            clauses.append([-lvs[i], -lvs[j]])

    # Linear in_loop[t] <=> (t >= loop_start) for t in 0..steps-1
    in_loop: list[int] = [loop_vars[0]]
    for t in range(1, steps):
        il = emitter.fresh()
        in_loop.append(il)
        clauses.append([-in_loop[t - 1], il])
        clauses.append([-loop_vars[t], il])
        clauses.append([-il, in_loop[t - 1], loop_vars[t]])

    # Linear fairness constraints over loop transitions t = l .. steps - 1
    for justice in spec.justices:
        j_nnf = _to_nnf(justice)
        j_sats = [emitter.fresh() for _ in range(steps)]
        clauses.append(j_sats)
        for t, jv in enumerate(j_sats):
            clauses.append([-jv, in_loop[t]])
            emitter.emit_implies([-jv], j_nnf, t)

    for enabled, taken in spec.compassions:
        e_neg_nnf = _to_nnf(enabled, neg=True)
        t_pos_nnf = _to_nnf(taken, neg=False)
        no_e = emitter.fresh()
        t_sats = [emitter.fresh() for _ in range(steps)]
        clauses.append([no_e, *t_sats])
        for t in range(steps):
            emitter.emit_implies([-no_e, -in_loop[t]], e_neg_nnf, t)
            clauses.append([-t_sats[t], in_loop[t]])
            emitter.emit_implies([-t_sats[t]], t_pos_nnf, t)

    if not with_property:
        return _compiled(spec, steps, emitter.next_id, clauses, loop_vars)

    bad_vars: list[int] = []

    for goal in spec.eventuallies:
        bv = emitter.fresh()
        bad_vars.append(bv)
        neg_goal = _to_nnf(goal, neg=True)
        for t in range(steps + 1):
            emitter.emit_implies([-bv], neg_goal, t)

    for trig, goal in spec.always_eventuallies:
        pos_trig = _to_nnf(trig, neg=False)
        neg_goal = _to_nnf(goal, neg=True)
        ngf = [emitter.fresh() for _ in range(steps + 1)]
        emitter.emit_implies([-ngf[steps]], neg_goal, steps)
        for t in range(steps):
            emitter.emit_implies([-ngf[t]], neg_goal, t)
            clauses.append([-ngf[t], ngf[t + 1]])
        ngf_loop = emitter.fresh()
        for l in range(steps):
            clauses.append([-ngf_loop, -loop_vars[l], ngf[l]])
        for t in range(steps):
            bv_pre = emitter.fresh()
            bad_vars.append(bv_pre)
            clauses.append([-bv_pre, -in_loop[t]])
            emitter.emit_implies([-bv_pre], pos_trig, t)
            clauses.append([-bv_pre, ngf[t]])

            bv_cyc = emitter.fresh()
            bad_vars.append(bv_cyc)
            clauses.append([-bv_cyc, in_loop[t]])
            emitter.emit_implies([-bv_cyc], pos_trig, t)
            clauses.append([-bv_cyc, ngf_loop])

    clauses.append(bad_vars)
    return _compiled(spec, steps, emitter.next_id, clauses, loop_vars)


def _build_ltl_completeness_cnf(spec: Spec, kind: str, prop) -> CompiledCNF:
    """Simple-path completeness check at bound `steps`: UNSAT proves that no simple path
    of length `steps` exists in the product graph (system state x liveness monitor x
    fairness obligation tracker), certifying that any infinite fair counterexample would
    already have produced a fair lasso of length <= `steps`."""
    steps = spec.steps
    next_id, lit_id, clauses, act_id = _build_base_system(steps, spec, include_init=True)
    emitter = _CNFEmitter(next_id, lit_id, act_id, clauses)
    width = len(spec.atoms)
    slot = {a: i for i, a in enumerate(spec.atoms)}

    extra_bools: list[list[int]] = [[] for _ in range(steps + 1)]
    extra_onehots: list[list[list[int]]] = [[] for _ in range(steps + 1)]

    # 1. Liveness monitor
    tr: list[int] = []
    if kind == "eventually":
        neg_goal = _to_nnf(prop, neg=True)
        for t in range(steps + 1):
            emitter.emit_implies([], neg_goal, t)
    else:
        trig, goal = prop
        pos_trig = _to_nnf(trig, neg=False)
        neg_goal = _to_nnf(goal, neg=True)
        tr = [emitter.fresh() for _ in range(steps + 1)]
        for t in range(steps + 1):
            extra_bools[t].append(tr[t])
        emitter.emit_implies([-tr[0]], pos_trig, 0)
        for t in range(steps + 1):
            emitter.emit_implies([-tr[t]], neg_goal, t)
        for t in range(steps):
            clauses.append([-tr[t], tr[t + 1]])
            emitter.emit_implies([tr[t], -tr[t + 1]], pos_trig, t + 1)

    # 2. Compassion cycle tracker (when r > 0)
    r = len(spec.compassions)
    m = len(spec.justices)
    in_cyc: list[int] = []
    avoid: list[list[int]] = []
    if r > 0:
        in_cyc = [emitter.fresh() for _ in range(steps + 1)]
        avoid = [[emitter.fresh() for _ in range(r)] for _ in range(steps + 1)]
        for t in range(steps + 1):
            extra_bools[t].append(in_cyc[t])
            extra_bools[t].extend(avoid[t])
            if kind == "always_eventually":
                clauses.append([-in_cyc[t], tr[t]])
            for j in range(r):
                clauses.append([in_cyc[t], -avoid[t][j]])
        for t in range(steps):
            clauses.append([-in_cyc[t], in_cyc[t + 1]])
            for j in range(r):
                clauses.append([-in_cyc[t], -avoid[t][j], avoid[t + 1][j]])
                clauses.append([-in_cyc[t], avoid[t][j], -avoid[t + 1][j]])
                e_neg = _to_nnf(spec.compassions[j][0], neg=True)
                emitter.emit_implies([-in_cyc[t], -avoid[t][j]], e_neg, t)

    # 3. Round-robin fairness phase counter when total obligations M = m + r >= 2
    total_obs = m + r
    if total_obs >= 2:
        ph = [[emitter.fresh() for _ in range(total_obs)] for _ in range(steps + 1)]
        for t in range(steps + 1):
            extra_onehots[t].append(ph[t])
            clauses.append(ph[t])
            for i in range(total_obs):
                for j in range(i + 1, total_obs):
                    clauses.append([-ph[t][i], -ph[t][j]])
        clauses.append([ph[0][0]])

        act_flag: list[int] | None = in_cyc if r > 0 else (tr if kind == "always_eventually" else None)
        if act_flag is not None:
            for t in range(steps + 1):
                clauses.append([act_flag[t], ph[t][0]])
            for t in range(steps):
                clauses.append([act_flag[t], ph[t + 1][0]])

        for t in range(steps):
            act_guard = [-act_flag[t]] if act_flag is not None else []
            for p in range(total_obs):
                nxt_p = (p + 1) % total_obs
                clauses.append([*act_guard, -ph[t][p], ph[t + 1][p], ph[t + 1][nxt_p]])
                if p < m:
                    o_pos = _to_nnf(spec.justices[p], neg=False)
                    o_neg = _to_nnf(spec.justices[p], neg=True)
                    emitter.emit_implies([*act_guard, -ph[t][p], ph[t + 1][nxt_p]], o_neg, t)
                    emitter.emit_implies([*act_guard, -ph[t][p], ph[t + 1][p]], o_pos, t)
                else:
                    j = p - m
                    t_pos = _to_nnf(spec.compassions[j][1], neg=False)
                    t_neg = _to_nnf(spec.compassions[j][1], neg=True)
                    clauses.append([*act_guard, -ph[t][p], ph[t + 1][nxt_p], -avoid[t][j]])
                    emitter.emit_implies([*act_guard, -ph[t][p], ph[t + 1][nxt_p]], t_neg, t)
                    emitter.emit_implies([*act_guard, -ph[t][p], ph[t + 1][p], avoid[t][j]], t_pos, t)

    # 4. Pairwise distinctness of product vertices for all 0 <= i < j <= steps.
    # One difference variable per one-hot group is only correct because exactly-one holds for
    # every group at every step 0..steps (state enums/ints via spec.rules one_hot, `ph` via the
    # tracker clauses above). A group without that invariant must use per-bit differences.
    bool_slots = [slot[(d.name, None)] for d in spec.decls if d.kind == "bool"]
    onehot_slots = [[slot[(d.name, v)] for v in d.values] for d in spec.decls if d.kind != "bool"]

    def vertex_groups(t: int) -> tuple[list[int], list[list[int]]]:
        base = t * width + 1
        s_bools = [base + s for s in bool_slots]
        s_onehots = [[base + s for s in grp] for grp in onehot_slots]
        return s_bools + extra_bools[t], s_onehots + extra_onehots[t]

    verts = [vertex_groups(t) for t in range(steps + 1)]
    for i in range(steps + 1):
        bi_list, gi_list = verts[i]
        for j in range(i + 1, steps + 1):
            bj_list, gj_list = verts[j]
            diffs = []
            for bi, bj in zip(bi_list, bj_list):
                d = emitter.fresh()
                diffs.append(d)
                clauses.append([-d, bi, bj])
                clauses.append([-d, -bi, -bj])
            for gi, gj in zip(gi_list, gj_list):
                d = emitter.fresh()
                diffs.append(d)
                for bi, bj in zip(gi, gj):
                    clauses.append([-d, -bi, -bj])
            clauses.append(diffs)

    return _compiled(spec, steps, emitter.next_id, clauses)


def _build_safety(spec: Spec, k: int, include_init: bool, inductive_step: bool) -> CompiledCNF:
    next_id, lit_id, clauses, act_id = _build_base_system(k, spec, include_init)
    emitter = _CNFEmitter(next_id, lit_id, act_id, clauses)
    if inductive_step:
        for forbid_expr in spec.forbids:
            neg_forbid = _to_nnf(forbid_expr, neg=True)
            for t in range(k):
                emitter.emit_implies([], neg_forbid, t)
    bad_vars = []
    for forbid_expr in spec.forbids:
        bv = emitter.fresh()
        bad_vars.append(bv)
        emitter.emit_implies([-bv], _to_nnf(forbid_expr, neg=False), k)
    clauses.append(bad_vars)
    return _compiled(spec, k, emitter.next_id, clauses)


def iter_phases(spec: Spec) -> Iterator[tuple[str, CompiledCNF]]:
    """Yield (phase name, CNF) lazily, in solving order. A phase is built only when the
    caller asks for it, so stopping at a terminal result skips the deeper formulas."""
    if spec.mode in ("ltl", "ltl_complete"):
        yield "ltl_lasso", _build_ltl_lasso_cnf(spec)
        if spec.mode == "ltl_complete":
            for goal in spec.eventuallies:
                yield "ltl_completeness", _build_ltl_completeness_cnf(spec, "eventually", goal)
            for ae in spec.always_eventuallies:
                yield "ltl_completeness", _build_ltl_completeness_cnf(spec, "always_eventually", ae)
        return
    base_name = "bmc" if spec.mode == "bmc" else "base_case"
    for d in range(spec.steps + 1):
        yield base_name, _build_safety(spec, d, True, False)
    if spec.mode == "induction":
        yield "inductive_step", _build_safety(spec, spec.steps + 1, False, True)


def fair_run_cnf(spec: Spec) -> CompiledCNF:
    """ltl / ltl_complete only: the lasso CNF without the property, i.e. "a fair lasso with
    `steps` transitions starting in `init` exists". It is expected to be SATISFIABLE. If it
    is UNSAT, no run checked by the lasso phase satisfies the fairness constraints (or every
    run deadlocks within `steps`), so a "no lasso" verdict would hold vacuously. (Like
    sanity_cnf, SAT is the good outcome, so it is not one of `iter_phases`.)"""
    return _build_ltl_lasso_cnf(spec, with_property=False)


def sanity_cnf(spec: Spec) -> CompiledCNF:
    """CNF of `init` and all `rule`s at step 0. It is expected to be SATISFIABLE; if it
    is UNSAT the constraints are contradictory and every safety/liveness verdict of the
    spec is vacuously VERIFIED. (The runner must interpret SAT as OK here, the opposite
    of the verification phases, so it is not one of `iter_phases`.)"""
    next_id, _, clauses, _ = _build_base_system(0, spec, include_init=True)
    return _compiled(spec, 0, next_id, clauses)
