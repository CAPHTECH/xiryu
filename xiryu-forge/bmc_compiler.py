"""Typed .xry specs from the Rust parser and shared CNF primitives for trace refinement.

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
# Largest nesting depth of one expression (Rust parser, Issue #126), checked on the tokens
# before any recursive parsing, so deeper input is a SPEC ERROR, not a RecursionError.
MAX_EXPR_DEPTH = 100
# Words of the expression syntax; a declaration with one of these names would be ambiguous.
RESERVED = frozenset({"not", "and", "or", "next", "unchanged", "havoc", "true", "false"})
MAX_CLAUSES_PER_TRANSITION = 250_000
# Internal names of map cells (`@<decl>.<i0>[.<i1>...]`) and indexed-action instances
# (`@a<action>.<j0>[.<j1>...]`). `@` cannot be written in a spec, so they never collide with user names.
_INTERNAL_NAME_RE = re.compile(r"@a?[0-9]+(?:\.[0-9]+)+")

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
    """A `map` / `set` / `rel` declaration. Each key tuple is one ordinary variable (a *cell*) whose
    internal name is `@<decl_index>.<i0>[.<i1>...]` and whose public name is `name[k]` or `name[k0,k1]`."""
    name: str
    decl_index: int
    is_set: bool
    key_kind: str  # "int" | "label" | "tuple"
    keys: tuple  # int keys / label strings (1-arg), or tuples of keys (multi-arg), parallel to `cells`
    value_kind: str  # "bool" | "enum" | "int"
    values: tuple  # as `Decl.values`
    cells: tuple  # internal cell names, parallel to `keys`
    line_no: int
    file: str | None = None
    key_domains: tuple = ()  # ((axis_kind, (keys...)), ...) per axis

    def public(self, key_index: int) -> str:
        k = self.keys[key_index]
        if isinstance(k, tuple):
            return f"{self.name}[{','.join(str(x) for x in k)}]"
        return f"{self.name}[{k}]"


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
